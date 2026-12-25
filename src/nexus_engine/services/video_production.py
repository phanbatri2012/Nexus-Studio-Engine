"""Checkpointed scene generation, captions and MP4 rendering."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import inspect
import json
import logging
import math
import os
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import imageio_ffmpeg

from nexus_engine.services import process_registry, security_logging, subtitle_layout
from nexus_engine.paths import (
    AUDIO_DIR,
    CAPTIONS_DIR,
    RENDERS_DIR,
    SCENES_DIR,
    SEGMENTS_DIR,
    THUMBNAILS_DIR,
    VISUAL_PLANS_DIR,
)
from nexus_engine.services import database as db
from nexus_engine.services.visual_action_translator import (
    normalize_visual_identity,
    remove_vietnamese_accents,
    translate_transcript_to_visual_action,
)

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 2 * 1024 * 1024 * 1024
TARGET_WIDTH = 1920
TARGET_HEIGHT = 1080
TARGET_FPS = 30
VIDEO_EXTENSION_POLICY_VERSION = "smart_extend_v1"
VIDEO_PROMPT_POLICY_VERSION = "duration_v2_flow_8_10"
FLOW_VIDEO_MIN_SECONDS = 8.0
FLOW_VIDEO_MAX_SECONDS = 10.0
VIDEO_DURATION_EPSILON_SECONDS = 0.12
VIDEO_HOLD_ONLY_MAX_SECONDS = 0.4
VIDEO_MAX_DURATION_FACTOR = 1.10
VIDEO_MAX_HOLD_AFTER_SLOWDOWN_SECONDS = 1.0
VIDEO_RENDER_PAD_SECONDS = 0.1
MAX_SCENE_VIDEO_GENERATION_ATTEMPTS = 2
SCENE_IMAGE_WIDTH = 1024
SCENE_IMAGE_HEIGHT = 576
PERCEPTUAL_HASH_IMAGE_SIZE = 32
PERCEPTUAL_HASH_SIZE = 8
PERCEPTUAL_DUPLICATE_DISTANCE = 6
LOW_VARIANCE_IMAGE_THRESHOLD = 2.0
LOW_VARIANCE_COLOR_DISTANCE = 8.0
MAX_PERCEPTUAL_DUPLICATE_RETRIES = 2
FLOW_IMAGE_RECONCILIATION_TTL_SECONDS = 600.0
FLOW_VIDEO_RECONCILIATION_TTL_SECONDS = 900.0
FLOW_MEDIA_RECONCILIATION_POLL_SECONDS = 30.0
FLOW_IMAGE_TRANSIENT_RETRY_DELAYS_SECONDS = (30.0, 60.0, 120.0)
FLOW_IMAGE_RATE_LIMIT_RETRY_DELAYS_SECONDS = (60.0, 120.0, 240.0)
FLOW_REMOTE_MAX_IN_FLIGHT = 4
MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS = 5
MAX_FLOW_FAILURE_HISTORY = 5
IMAGE_VALIDATION_VERSION = 1
VISUAL_PLAN_HASH_SCHEMA_VERSION = "scene_thumbnail_v2"
PERCEPTUAL_RETRY_DIRECTIONS = (
    "Use a substantially different camera distance, viewpoint, and subject arrangement",
    "Change the foreground, background, direction of movement, and visual hierarchy completely",
)
_WHISPER_LOCK = threading.Lock()
_WHISPER_MODEL = None
_WHISPER_DEVICE = ""
_ENCODER_LOCK = threading.Lock()
_ENCODER = ""


class VideoProductionError(RuntimeError):
    pass


class SceneVisualDuplicateError(VideoProductionError):
    pass


class SceneVideoDuplicateError(VideoProductionError):
    pass


def _parse_utc_timestamp(value: object) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value or ""))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _seconds_until(value: object) -> float:
    parsed = _parse_utc_timestamp(value)
    if parsed is None:
        return 0.0
    return max(0.0, (parsed - dt.datetime.now(dt.timezone.utc)).total_seconds())


def _seconds_since(value: object) -> float:
    parsed = _parse_utc_timestamp(value)
    if parsed is None:
        return 0.0
    return max(0.0, (dt.datetime.now(dt.timezone.utc) - parsed).total_seconds())


async def _best_effort_cancel_flow_request(worker, request_key: str) -> bool:
    cancel = getattr(worker, "cancel_generation_for_prompt", None)
    if not callable(cancel) or not request_key:
        return False
    result = cancel(f"AYT-{request_key}")
    if inspect.isawaitable(result):
        result = await result
    return bool(result) if isinstance(result, bool) else False


def _fallback_flow_receipt(
    *,
    request_key: str,
    media_type: str,
    scene_index: int,
    project_id: str,
    prompt_hash: str,
    frame_hashes: list[str],
    attempt: int,
    deadline_seconds: float,
) -> dict[str, object]:
    submitted_at = dt.datetime.now(dt.timezone.utc)
    return {
        "request_key": request_key,
        "media_type": media_type,
        "scene_index": int(scene_index),
        "project_id": project_id,
        "prompt_hash": prompt_hash,
        "frame_hashes": list(frame_hashes),
        "submitted_at": submitted_at.isoformat(),
        "deadline_at": (
            submitted_at + dt.timedelta(seconds=max(0.0, deadline_seconds))
        ).isoformat(),
        "identity_keys": [f"request:{request_key}", f"prompt:{prompt_hash}"],
        "attempt": max(1, int(attempt or 1)),
    }


VIDEO_FAILURE_STAGE_BY_ERROR = {
    "FlowAgentInteractionError": "agent_interaction",
    "FlowAgentSettingsError": "agent_settings",
    "FlowCreditExhausted": "credit_exhausted",
    "FlowImageCreditExhausted": "image_credit_exhausted",
    "FlowVideoCreditExhausted": "video_credit_exhausted",
    "FlowFrameAttachmentError": "frame_sync",
    "FlowModeError": "legacy_video_mode",
    "FlowSubmissionError": "submit",
    "FlowGenerationStartError": "generation_start",
    "FlowGenerationTimeout": "generation_timeout",
    "FlowAgentStalledError": "generation_timeout",
    "FlowVideoWaitExpired": "generation_timeout",
    "FlowVideoPending": "reconciliation",
    "FlowResultMissingError": "result_missing",
    "FlowUiStateError": "ui_state",
    "SceneVideoDuplicateError": "output_validation",
}


def _safe_reason_code(error: Exception) -> str:
    explicit = str(getattr(error, "reason_code", "") or "").strip().casefold()
    if explicit and re.fullmatch(r"[a-z0-9_]+", explicit):
        return explicit
    class_name = type(error).__name__
    snake_name = re.sub(r"(?<!^)(?=[A-Z])", "_", class_name).casefold()
    return snake_name if re.fullmatch(r"[a-z0-9_]+", snake_name) else "video_generation_failed"


def _is_playwright_cdp_disconnect(error: Exception) -> bool:
    error_text = str(error).casefold()
    return bool(
        type(error).__module__.startswith("playwright")
        and any(
            token in error_text
            for token in (
                "browser has been closed",
                "browser closed",
                "connection closed",
                "target closed",
                "page closed",
                "econnrefused",
                "socket hang up",
                "websocket error",
            )
        )
    )


def _bounded_non_negative_int(value: object, default: int = 0) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return max(0, int(default))


def _flow_failure_metadata(
    metadata: dict | None,
    error: Exception | str,
    *,
    stage: str,
    reason_code: str,
) -> dict:
    """Append one redacted, bounded diagnostic entry without storing prompts."""
    current = dict(metadata or {})
    safe_error = str(security_logging.redact_sensitive(error))[:1000]
    safe_error = re.sub(
        r"(?is)\b((?:negative[_ -]?)?(?:safe[_ -]?)?prompt\s*[:=]\s*)[^\r\n]+",
        r"\1[REDACTED]",
        safe_error,
    )
    safe_stage = stage if re.fullmatch(r"[a-z0-9_]+", stage or "") else "image_generation"
    safe_reason = (
        reason_code
        if re.fullmatch(r"[a-z0-9_]+", reason_code or "")
        else "flow_image_generation_failed"
    )
    raw_history = current.get("failure_history")
    history = [dict(item) for item in raw_history or [] if isinstance(item, dict)]
    history.append(
        {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "stage": safe_stage,
            "reason_code": safe_reason,
            "error": safe_error,
        }
    )
    current.update(
        {
            "failure_history": history[-MAX_FLOW_FAILURE_HISTORY:],
            "last_error": safe_error,
            "last_failure_stage": safe_stage,
            "last_reason_code": safe_reason,
            # Backward-compatible fields consumed by existing diagnostics.
            "error": safe_error,
            "failure_stage": safe_stage,
            "reason_code": safe_reason,
        }
    )
    return current


def _reserve_flow_image_submission(metadata: dict) -> tuple[dict, int]:
    """Reserve one actual Flow submission in the current manual retry epoch."""
    from nexus_engine.services.google_flow_worker import FlowImageNeedsAttention

    current = dict(metadata)
    cycle_count = _bounded_non_negative_int(current.get("submission_count"))
    if cycle_count >= MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS:
        raise FlowImageNeedsAttention(
            f"Đã đạt giới hạn {MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS} lượt gửi Google Flow "
            "trong chu kỳ hiện tại.",
            reason_code="flow_max_attempts_exceeded",
        )
    cycle_count += 1
    total_count = _bounded_non_negative_int(current.get("submission_count_total")) + 1
    current["submission_count"] = cycle_count
    current["submission_count_total"] = total_count
    current["generation_attempt"] = cycle_count
    return current, cycle_count


def _video_failure_details(error: Exception) -> dict[str, str]:
    return {
        "failure_stage": VIDEO_FAILURE_STAGE_BY_ERROR.get(
            type(error).__name__,
            "video_generation",
        ),
        "reason_code": _safe_reason_code(error),
    }


def _empty_intro_video_summary(*, enabled: bool) -> dict:
    return {
        "enabled": bool(enabled),
        "requested_count": 0,
        "generated_count": 0,
        "fallback_count": 0,
        "fallback_scenes": [],
        "duration_retry_count": 0,
        "short_clip_count": 0,
        "short_clip_scenes": [],
    }


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


ImagePerceptualFingerprint = tuple[int, tuple[float, float, float], float]


@dataclass(frozen=True)
class ValidatedImageArtifact:
    path: Path
    sha256: str
    fingerprint: ImagePerceptualFingerprint
    size_bytes: int
    mtime_ns: int
    width: int
    height: int


def _image_perceptual_details(
    path: Path,
) -> tuple[ImagePerceptualFingerprint, int, int]:
    """Return a structure-sensitive image hash plus low-variance safeguards."""
    from PIL import Image, ImageStat

    with Image.open(path) as source:
        width, height = source.size
        rgb = source.convert("RGB")
        color_sample = rgb.resize((64, 64), Image.Resampling.LANCZOS)
        color_statistics = ImageStat.Stat(color_sample)
        mean_rgb = tuple(float(value) for value in color_statistics.mean[:3])
        grayscale_deviation = float(
            ImageStat.Stat(color_sample.convert("L")).stddev[0]
        )
        grayscale = rgb.convert("L").resize(
            (PERCEPTUAL_HASH_IMAGE_SIZE, PERCEPTUAL_HASH_IMAGE_SIZE),
            Image.Resampling.LANCZOS,
        )
        pixels = list(grayscale.tobytes())

    cosine_table = [
        [
            math.cos(
                (2 * coordinate + 1)
                * frequency
                * math.pi
                / (2 * PERCEPTUAL_HASH_IMAGE_SIZE)
            )
            for coordinate in range(PERCEPTUAL_HASH_IMAGE_SIZE)
        ]
        for frequency in range(PERCEPTUAL_HASH_SIZE)
    ]
    coefficients: list[float] = []
    for vertical_frequency in range(PERCEPTUAL_HASH_SIZE):
        vertical_scale = (
            1 / math.sqrt(2) if vertical_frequency == 0 else 1.0
        )
        for horizontal_frequency in range(PERCEPTUAL_HASH_SIZE):
            horizontal_scale = (
                1 / math.sqrt(2) if horizontal_frequency == 0 else 1.0
            )
            total = 0.0
            for y_coordinate in range(PERCEPTUAL_HASH_IMAGE_SIZE):
                row_offset = y_coordinate * PERCEPTUAL_HASH_IMAGE_SIZE
                vertical_weight = cosine_table[vertical_frequency][y_coordinate]
                for x_coordinate in range(PERCEPTUAL_HASH_IMAGE_SIZE):
                    total += (
                        pixels[row_offset + x_coordinate]
                        * cosine_table[horizontal_frequency][x_coordinate]
                        * vertical_weight
                    )
            coefficients.append(
                0.25 * horizontal_scale * vertical_scale * total
            )

    median_value = statistics.median(coefficients[1:])
    perceptual_hash = 0
    for coefficient in coefficients[1:]:
        perceptual_hash = (perceptual_hash << 1) | int(
            coefficient > median_value
        )
    return (perceptual_hash, mean_rgb, grayscale_deviation), width, height


def _image_perceptual_fingerprint(path: Path) -> ImagePerceptualFingerprint:
    return _image_perceptual_details(path)[0]


def _validate_image_file(path: Path) -> ValidatedImageArtifact:
    try:
        stat = path.stat()
    except OSError as exc:
        raise OSError(f"Scene image is missing: {path}") from exc
    if stat.st_size <= 0:
        raise OSError(f"Scene image is empty: {path}")
    try:
        fingerprint, width, height = _image_perceptual_details(path)
    except Exception as exc:
        raise OSError(f"Scene image cannot be decoded: {path}") from exc
    if width < 800 or height < 400 or width / max(1, height) < 1.15:
        raise OSError(
            f"Scene image does not meet widescreen validation ({width}x{height}): {path}"
        )
    sha256 = _sha256_file(path)
    final_stat = path.stat()
    if (
        final_stat.st_size != stat.st_size
        or final_stat.st_mtime_ns != stat.st_mtime_ns
    ):
        raise OSError(f"Scene image changed during validation: {path}")
    return ValidatedImageArtifact(
        path=path,
        sha256=sha256,
        fingerprint=fingerprint,
        size_bytes=int(final_stat.st_size),
        mtime_ns=int(final_stat.st_mtime_ns),
        width=int(width),
        height=int(height),
    )


def _image_validation_metadata(validation: ValidatedImageArtifact) -> dict[str, object]:
    phash, mean_rgb, grayscale_stddev = validation.fingerprint
    return {
        "validation_version": IMAGE_VALIDATION_VERSION,
        "sha256": validation.sha256,
        "phash_hex": f"{phash:016x}",
        "mean_rgb": [float(value) for value in mean_rgb],
        "grayscale_stddev": float(grayscale_stddev),
        "size_bytes": validation.size_bytes,
        "mtime_ns": validation.mtime_ns,
        "width": validation.width,
        "height": validation.height,
    }


def _cached_image_validation(artifact: dict) -> ValidatedImageArtifact | None:
    path_value = str(artifact.get("path") or "").strip()
    metadata = artifact.get("metadata") if isinstance(artifact.get("metadata"), dict) else {}
    cached = metadata.get("image_validation_v1") if isinstance(metadata, dict) else None
    if not path_value or not isinstance(cached, dict):
        return None
    try:
        if int(cached.get("validation_version") or 0) != IMAGE_VALIDATION_VERSION:
            return None
        path = Path(path_value)
        stat = path.stat()
        size_bytes = int(cached.get("size_bytes") or 0)
        mtime_ns = int(cached.get("mtime_ns") or 0)
        width = int(cached.get("width") or 0)
        height = int(cached.get("height") or 0)
        sha256 = str(cached.get("sha256") or "")
        phash_hex = str(cached.get("phash_hex") or "")
        mean_values = cached.get("mean_rgb")
        grayscale_stddev = float(cached.get("grayscale_stddev"))
        if (
            stat.st_size <= 0
            or stat.st_size != size_bytes
            or stat.st_mtime_ns != mtime_ns
            or width < 800
            or height < 400
            or width / max(1, height) < 1.15
            or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256)
            or not re.fullmatch(r"[0-9a-fA-F]+", phash_hex)
            or not isinstance(mean_values, list)
            or len(mean_values) != 3
        ):
            return None
        fingerprint: ImagePerceptualFingerprint = (
            int(phash_hex, 16),
            tuple(float(value) for value in mean_values),
            grayscale_stddev,
        )
    except (OSError, TypeError, ValueError):
        return None
    return ValidatedImageArtifact(
        path=path,
        sha256=sha256.lower(),
        fingerprint=fingerprint,
        size_bytes=size_bytes,
        mtime_ns=mtime_ns,
        width=width,
        height=height,
    )


def _backfill_image_validation(
    artifact: dict,
    validation: ValidatedImageArtifact,
) -> dict:
    metadata = artifact.get("metadata") if isinstance(artifact.get("metadata"), dict) else {}
    return db.upsert_video_artifact(
        video_id=int(artifact["video_id"]),
        artifact_type=str(artifact["artifact_type"]),
        path=str(validation.path),
        content_hash=str(artifact.get("content_hash") or ""),
        status=str(artifact.get("status") or "completed"),
        mime_type=str(artifact.get("mime_type") or "image/png"),
        size_bytes=validation.size_bytes,
        duration_seconds=artifact.get("duration_seconds"),
        width=validation.width,
        height=validation.height,
        codecs=artifact.get("codecs") if isinstance(artifact.get("codecs"), dict) else {},
        metadata={
            **metadata,
            "image_validation_v1": _image_validation_metadata(validation),
        },
    )


def _validated_image_artifact(
    artifact: dict,
    *,
    expected_content_hash: str,
    counters: dict[str, int] | None = None,
) -> ValidatedImageArtifact | None:
    if (
        str(artifact.get("status") or "") != "completed"
        or str(artifact.get("content_hash") or "") != expected_content_hash
    ):
        return None
    cached = _cached_image_validation(artifact)
    if cached is not None:
        if counters is not None:
            counters["cache_hits"] = counters.get("cache_hits", 0) + 1
        return cached
    if counters is not None:
        counters["cache_misses"] = counters.get("cache_misses", 0) + 1
        counters["files_hashed"] = counters.get("files_hashed", 0) + 1
        counters["files_decoded"] = counters.get("files_decoded", 0) + 1
    try:
        validation = _validate_image_file(Path(str(artifact.get("path") or "")))
    except OSError:
        return None
    _backfill_image_validation(artifact, validation)
    return validation


def _legacy_scene_hash_candidates(
    video_id: int,
    scene: dict,
    artifact: dict,
    profile: dict | None,
    negative_prompt: str,
    reference_hash: str,
) -> set[str]:
    legacy_scenes = [dict(scene)]
    metadata = artifact.get("metadata") if isinstance(artifact.get("metadata"), dict) else {}
    if "duration" in metadata:
        scene_with_original_duration = dict(scene)
        scene_with_original_duration["duration"] = metadata.get("duration")
        if scene_with_original_duration != legacy_scenes[0]:
            legacy_scenes.append(scene_with_original_duration)
    return {
        _legacy_scene_hash(
            video_id,
            legacy_scene,
            profile,
            negative_prompt,
            reference_hash,
        )
        for legacy_scene in legacy_scenes
    }


_SCENE_PLAN_FIELD_NAMES = (
    "index",
    "start",
    "end",
    "duration",
    "transcript",
    "is_video",
    "media_type",
    "subject",
    "action",
    "setting",
    "era",
    "composition",
    "lighting",
    "color",
    "prompt",
    "primary_reference_id",
    "reference_path",
)


def _scene_plan_fields(scene: dict) -> dict:
    return {
        key: scene.get(key)
        for key in _SCENE_PLAN_FIELD_NAMES
        if key in scene
    }


def _body_scenes_match_across_reindex(old_scene: dict, new_scene: dict) -> bool:
    if (
        old_scene.get("is_video")
        or old_scene.get("media_type") == "video"
        or new_scene.get("is_video")
        or new_scene.get("media_type") == "video"
    ):
        return False
    try:
        if int(old_scene.get("index", -1)) == int(new_scene.get("index", -1)):
            return False
    except (TypeError, ValueError):
        return False
    ignored = {"index", "duration", "is_video", "media_type"}
    old_payload = {key: value for key, value in old_scene.items() if key not in ignored}
    new_payload = {key: value for key, value in new_scene.items() if key not in ignored}
    return old_payload == new_payload


def _resolve_reusable_scene_image_artifact(
    *,
    video_id: int,
    scene: dict,
    profile: dict | None,
    negative_prompt: str,
    reference_hash: str,
    preferred_artifact: dict | None = None,
    reindex_candidates: list[dict] | None = None,
    counters: dict[str, int] | None = None,
) -> tuple[dict, ValidatedImageArtifact] | None:
    """Find and promote a valid current or legacy scene image cache entry."""
    artifact_type = f"scene:{scene['index']}"
    current_hash = _scene_hash(
        video_id,
        scene,
        profile,
        negative_prompt,
        reference_hash,
    )
    candidates: list[dict] = []
    if isinstance(preferred_artifact, dict):
        candidates.append(preferred_artifact)

    seen_ids = {
        int(candidate.get("id") or 0)
        for candidate in candidates
        if int(candidate.get("id") or 0) > 0
    }
    for candidate in reversed(db.list_video_artifacts(video_id, artifact_type)):
        candidate_id = int(candidate.get("id") or 0)
        if candidate_id > 0 and candidate_id in seen_ids:
            continue
        candidates.append(candidate)
        if candidate_id > 0:
            seen_ids.add(candidate_id)

    for candidate in candidates:
        if str(candidate.get("status") or "") != "completed":
            continue
        actual_hash = str(candidate.get("content_hash") or "")
        if actual_hash != current_hash and actual_hash not in _legacy_scene_hash_candidates(
            video_id,
            scene,
            candidate,
            profile,
            negative_prompt,
            reference_hash,
        ):
            continue
        validation = _validated_image_artifact(
            candidate,
            expected_content_hash=actual_hash,
            counters=counters,
        )
        if validation is None:
            continue
        if actual_hash == current_hash:
            return candidate, validation

        metadata = candidate.get("metadata") if isinstance(candidate.get("metadata"), dict) else {}
        promoted = db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(validation.path),
            content_hash=current_hash,
            status="completed",
            mime_type=str(candidate.get("mime_type") or "image/png"),
            size_bytes=validation.size_bytes,
            duration_seconds=candidate.get("duration_seconds"),
            width=validation.width,
            height=validation.height,
            codecs=candidate.get("codecs") if isinstance(candidate.get("codecs"), dict) else {},
            metadata={
                **metadata,
                "image_validation_v1": _image_validation_metadata(validation),
            },
        )
        logger.info(
            "Promoted legacy scene image cache video=%s scene=%s artifact=%s",
            video_id,
            scene.get("index"),
            candidate.get("id"),
        )
        return promoted, validation

    current_scene_fields = _scene_plan_fields(scene)
    if current_scene_fields.get("is_video") or current_scene_fields.get("media_type") == "video":
        return None
    for candidate in reindex_candidates or []:
        if str(candidate.get("artifact_type") or "") == artifact_type:
            continue
        if str(candidate.get("status") or "") != "completed":
            continue
        metadata = candidate.get("metadata")
        if not isinstance(metadata, dict):
            continue
        candidate_scene = _scene_plan_fields(metadata)
        if not _body_scenes_match_across_reindex(candidate_scene, current_scene_fields):
            continue
        actual_hash = str(candidate.get("content_hash") or "")
        valid_source_hashes = {
            _scene_hash(
                video_id,
                candidate_scene,
                profile,
                negative_prompt,
                reference_hash,
            ),
            _legacy_scene_hash(
                video_id,
                candidate_scene,
                profile,
                negative_prompt,
                reference_hash,
            ),
        }
        if actual_hash not in valid_source_hashes:
            continue
        validation = _validated_image_artifact(
            candidate,
            expected_content_hash=actual_hash,
            counters=counters,
        )
        if validation is None:
            continue
        promoted = db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(validation.path),
            content_hash=current_hash,
            status="completed",
            mime_type=str(candidate.get("mime_type") or "image/png"),
            size_bytes=validation.size_bytes,
            duration_seconds=candidate.get("duration_seconds"),
            width=validation.width,
            height=validation.height,
            codecs=candidate.get("codecs") if isinstance(candidate.get("codecs"), dict) else {},
            metadata={
                **metadata,
                **current_scene_fields,
                "reindexed_from_scene": candidate_scene.get("index"),
                "image_validation_v1": _image_validation_metadata(validation),
            },
        )
        logger.info(
            "Promoted reindexed body scene image video=%s old_scene=%s new_scene=%s artifact=%s",
            video_id,
            candidate_scene.get("index"),
            scene.get("index"),
            candidate.get("id"),
        )
        return promoted, validation
    return None


def _cached_reference_hash(
    path: Path | None,
    cache: dict[tuple[str, int, int], str] | None,
) -> str:
    if path is None:
        return ""
    stat = path.stat()
    key = (str(path.resolve()), int(stat.st_size), int(stat.st_mtime_ns))
    if cache is not None and key in cache:
        return cache[key]
    value = _sha256_file(path)
    if cache is not None:
        cache[key] = value
    return value


def _perceptual_fingerprints_match(
    first: ImagePerceptualFingerprint,
    second: ImagePerceptualFingerprint,
) -> bool:
    hash_distance = (first[0] ^ second[0]).bit_count()
    if hash_distance > PERCEPTUAL_DUPLICATE_DISTANCE:
        return False
    if (
        first[2] <= LOW_VARIANCE_IMAGE_THRESHOLD
        and second[2] <= LOW_VARIANCE_IMAGE_THRESHOLD
    ):
        color_distance = math.dist(first[1], second[1])
        return color_distance <= LOW_VARIANCE_COLOR_DISTANCE
    return True


def _matches_existing_perceptual_fingerprint(
    candidate: ImagePerceptualFingerprint,
    existing: list[ImagePerceptualFingerprint] | None,
) -> bool:
    return any(
        _perceptual_fingerprints_match(candidate, fingerprint)
        for fingerprint in existing or []
    )


def _build_perceptual_retry_prompt(
    base_prompt: str,
    scene: dict,
    retry_index: int,
) -> str:
    direction = PERCEPTUAL_RETRY_DIRECTIONS[
        (retry_index - 1) % len(PERCEPTUAL_RETRY_DIRECTIONS)
    ]
    action = re.sub(r"\s+", " ", str(scene.get("action") or "")).strip()
    action_instruction = f" Keep the narrative event: {action}." if action else ""
    return (
        f"{base_prompt} Visual uniqueness requirement: {direction}."
        f"{action_instruction} Do not reuse any earlier composition or image layout."
    )


def _build_manual_recovery_prompt(
    base_prompt: str,
    scene: dict,
    manual_retry_epoch: int,
) -> str:
    if manual_retry_epoch <= 0:
        return base_prompt
    direction = PERCEPTUAL_RETRY_DIRECTIONS[
        (manual_retry_epoch - 1) % len(PERCEPTUAL_RETRY_DIRECTIONS)
    ]
    action = re.sub(r"\s+", " ", str(scene.get("action") or "")).strip()
    action_instruction = f" Preserve the narrative event: {action}." if action else ""
    return (
        f"{base_prompt} Manual recovery composition {manual_retry_epoch}: {direction}."
        f"{action_instruction} Use a new layout on the current Canvas."
    )


def _parse_timestamp(value: str) -> float:
    parts = [int(part) for part in value.split(":")]
    if len(parts) == 2:
        minutes, seconds = parts
        return float(minutes * 60 + seconds)
    if len(parts) == 3:
        hours, minutes, seconds = parts
        return float(hours * 3600 + minutes * 60 + seconds)
    raise ValueError("Invalid timestamp")


def extract_chapters(generated_script: str, duration_seconds: float) -> list[dict]:
    match = re.search(
        r"### \[CHAPTERS\]\s*(.*?)(?=\n### \[|\Z)",
        generated_script or "",
        flags=re.DOTALL | re.IGNORECASE,
    )
    chapter_text = match.group(1) if match else generated_script or ""
    candidates = []
    pattern = re.compile(
        r"(?m)^\s*(?P<time>\d{1,2}:\d{2}(?::\d{2})?)\s*[-–—:]\s*(?P<title>.+?)\s*$"
    )
    for item in pattern.finditer(chapter_text):
        try:
            start = _parse_timestamp(item.group("time"))
        except ValueError:
            continue
        if start < 0 or start >= duration_seconds:
            continue
        title = re.sub(r"\s+", " ", item.group("title")).strip()
        if title:
            candidates.append({"start": start, "title": title})
    candidates.sort(key=lambda item: item["start"])
    deduplicated = []
    for chapter in candidates:
        if deduplicated and chapter["start"] <= deduplicated[-1]["start"]:
            continue
        deduplicated.append(chapter)
    if not deduplicated:
        raise VideoProductionError("Chapters không có timestamp hợp lệ để dựng video.")
    if deduplicated[0]["start"] > 1:
        deduplicated.insert(0, {"start": 0.0, "title": "Mở đầu"})
    for index, chapter in enumerate(deduplicated):
        end = (
            deduplicated[index + 1]["start"]
            if index + 1 < len(deduplicated)
            else duration_seconds
        )
        chapter["end"] = max(chapter["start"] + 0.1, end)
        chapter["duration"] = chapter["end"] - chapter["start"]
    return deduplicated


def _parse_srt_time(value: str) -> float:
    return subtitle_layout.parse_srt_time(value)


def parse_srt_segments(srt_path: Path) -> list[dict]:
    segments = subtitle_layout.parse_srt(srt_path)
    if not segments:
        raise VideoProductionError("SRT không có lời thoại hợp lệ để lập cảnh.")
    return segments


def _extract_normalized_words(text: str) -> list[str]:
    """Extract lowercase words with Vietnamese diacritics stripped."""
    clean = remove_vietnamese_accents(str(text or "").lower())
    return [w for w in re.findall(r"\w+", clean) if len(w) > 1]


def _finite_nonnegative_seconds(value: object) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(parsed):
        return 0.0
    return max(0.0, parsed)


def extract_intro_boundary(
    generated_script: str,
    captions: list[dict],
    duration_seconds: float,
) -> float:
    """Extract the ending timestamp (in seconds) of the intro/hook section from script and captions.
    
    Uses a robust 3-tier matching engine:
    1. Tail N-gram phrase matching on ### [INTRO].
    2. Head N-gram phrase matching on ### [BODY] (cross-verification).
    3. Word-density ratio anchor and chapter fallbacks.
    """
    if not generated_script or not captions:
        return 0.0
    safe_duration = _finite_nonnegative_seconds(duration_seconds)

    intro_match = re.search(
        r"### \[(?:INTRO|MỞ ĐẦU|PHẦN 1: MỞ ĐẦU|MO DAU)\]\s*\n(.*?)(?=\n### \[|\Z)",
        generated_script,
        flags=re.DOTALL | re.IGNORECASE,
    )
    body_match = re.search(
        r"### \[(?:BODY|THÂN BÀI|PHẦN 2|NOI DUNG)\]\s*\n(.*?)(?=\n### \[|\Z)",
        generated_script,
        flags=re.DOTALL | re.IGNORECASE,
    )

    if not intro_match:
        fallback_boundary = min(24.0, max(8.0, safe_duration * 0.15))
        logger.warning(
            "intro_boundary state=fallback reason=intro_marker_missing "
            "duration=%.3f boundary=%.3f",
            safe_duration,
            fallback_boundary,
        )
        return fallback_boundary

    intro_words = _extract_normalized_words(intro_match.group(1))
    if len(intro_words) < 5:
        fallback_boundary = min(24.0, max(8.0, safe_duration * 0.15))
        logger.warning(
            "intro_boundary state=fallback reason=intro_section_too_short "
            "duration=%.3f boundary=%.3f",
            safe_duration,
            fallback_boundary,
        )
        return fallback_boundary

    all_script_words = _extract_normalized_words(generated_script)
    intro_ratio = len(intro_words) / max(1, len(all_script_words))
    expected_time = max(8.0, intro_ratio * safe_duration)
    max_search_time = min(
        safe_duration * 0.8,
        max(expected_time * 2.0, expected_time + 40.0, 180.0),
    )

    # 1. Match tail of Intro (last 6-10 words)
    tail_words = intro_words[-10:] if len(intro_words) >= 10 else intro_words
    tail_candidates: list[tuple[float, float]] = []

    for i, cap in enumerate(captions):
        start_time = float(cap.get("start") or 0.0)
        end_time = float(cap.get("end") or 0.0)
        if start_time > max_search_time:
            break

        single_words = set(_extract_normalized_words(cap.get("text", "")))
        match_count = sum(1 for w in tail_words if w in single_words)
        score = match_count / len(tail_words)

        if score < 0.5 and i + 1 < len(captions):
            combined_words = single_words | set(
                _extract_normalized_words(captions[i + 1].get("text", ""))
            )
            comb_count = sum(1 for w in tail_words if w in combined_words)
            comb_score = comb_count / len(tail_words)
            if comb_score >= 0.5:
                score = comb_score
                end_time = float(captions[i + 1].get("end") or end_time)

        if score >= 0.4:
            prox_penalty = abs(end_time - expected_time) / max(1.0, safe_duration)
            adj_score = score - (prox_penalty * 0.2)
            tail_candidates.append((adj_score, end_time))

    # 2. Match head of Body (first 6-10 words) as dual verification
    body_head_time = 0.0
    if body_match:
        body_words = _extract_normalized_words(body_match.group(1))
        if len(body_words) >= 5:
            head_words = body_words[:10]
            best_head_score = 0.0
            for i, cap in enumerate(captions):
                start_time = float(cap.get("start") or 0.0)
                if start_time > max_search_time:
                    break
                single_words = set(_extract_normalized_words(cap.get("text", "")))
                head_score = sum(1 for w in head_words if w in single_words) / len(head_words)
                if head_score < 0.5 and i + 1 < len(captions):
                    comb_words = single_words | set(
                        _extract_normalized_words(captions[i + 1].get("text", ""))
                    )
                    head_score = sum(1 for w in head_words if w in comb_words) / len(head_words)
                if head_score >= 0.4 and head_score > best_head_score:
                    best_head_score = head_score
                    body_head_time = start_time

    # Best decision
    if tail_candidates:
        tail_candidates.sort(key=lambda x: x[0], reverse=True)
        best_tail_score, best_tail_time = tail_candidates[0]
        if body_head_time > 0 and abs(best_tail_time - body_head_time) <= 5.0:
            return max(best_tail_time, body_head_time)
        if best_tail_score >= 0.4:
            return best_tail_time

    if body_head_time > 0:
        return body_head_time

    # 3. Chapter fallback
    try:
        chapters = extract_chapters(generated_script, safe_duration)
        if len(chapters) >= 2:
            ch1_start = float(chapters[1]["start"])
            if 6.0 <= ch1_start <= max_search_time:
                return ch1_start
    except Exception:
        pass

    return min(max_search_time, max(8.0, expected_time))


def _normalized_caption_entries(
    captions: list[dict],
    duration_seconds: float,
) -> list[dict]:
    normalized: list[dict] = []
    for item in captions:
        try:
            start = max(0.0, min(duration_seconds, float(item.get("start") or 0.0)))
            end = max(start, min(duration_seconds, float(item.get("end") or start)))
        except (AttributeError, TypeError, ValueError):
            continue
        text = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()
        if text:
            normalized.append({"start": start, "end": end, "text": text})
    return normalized


def _caption_timed_words(caption: dict) -> list[tuple[str, float]]:
    words = re.findall(r"\S+", str(caption.get("text") or ""))
    if not words:
        return []
    start = float(caption.get("start") or 0.0)
    end = max(start, float(caption.get("end") or start))
    step = (end - start) / len(words) if end > start else 0.0
    return [
        (word, start + (index + 0.5) * step if step > 0 else start)
        for index, word in enumerate(words)
    ]


def _choose_intro_video_partition(
    requested_end: float,
    total_duration: float,
    preferred_seconds: float,
) -> tuple[int, float]:
    """Return a bounded clip count and effective intro end for 8-10s Flow clips."""
    total = _finite_nonnegative_seconds(total_duration)
    requested = min(total, _finite_nonnegative_seconds(requested_end))
    preferred_value = _finite_nonnegative_seconds(preferred_seconds)
    if preferred_value <= 0:
        preferred_value = FLOW_VIDEO_MIN_SECONDS
    preferred = max(
        FLOW_VIDEO_MIN_SECONDS,
        min(FLOW_VIDEO_MAX_SECONDS, preferred_value),
    )
    if requested <= 0 or total <= 0:
        return 0, 0.0
    if requested < FLOW_VIDEO_MIN_SECONDS:
        return 1, requested

    minimum_count = max(1, math.ceil((requested / FLOW_VIDEO_MAX_SECONDS) - 1e-9))
    maximum_count = max(0, math.floor((requested / FLOW_VIDEO_MIN_SECONDS) + 1e-9))
    if minimum_count <= maximum_count:
        return minimum_count, requested

    candidates: list[tuple[int, float]] = []
    under_count = math.floor(requested / FLOW_VIDEO_MAX_SECONDS)
    if under_count >= 1:
        candidates.append((under_count, under_count * FLOW_VIDEO_MAX_SECONDS))
    over_count = math.ceil(requested / FLOW_VIDEO_MIN_SECONDS)
    over_end = over_count * FLOW_VIDEO_MIN_SECONDS
    if over_count >= 1 and over_end <= total + 1e-9:
        candidates.append((over_count, min(total, over_end)))
    if not candidates:
        return 1, min(total, FLOW_VIDEO_MAX_SECONDS)
    return min(
        candidates,
        key=lambda item: (
            abs(item[1] - requested),
            item[0],
            abs((item[1] / item[0]) - preferred),
        ),
    )


def build_scene_windows(
    captions: list[dict],
    duration_seconds: float,
    *,
    minimum_seconds: float = 25,
    target_seconds: float = 30,
    maximum_seconds: float = 35,
    intro_end_seconds: float = 0.0,
    intro_target_seconds: float = 8.0,
    enable_intro_video: bool = True,
) -> list[dict]:
    """Group real caption timestamps into bounded visual-planning windows,
    allocating ~8s video scenes for the intro section and ~30s image scenes for the body.
    """
    if not 1 <= minimum_seconds <= target_seconds <= maximum_seconds:
        raise ValueError("Scene duration settings are inconsistent.")
    total_duration = _finite_nonnegative_seconds(duration_seconds)
    normalized_captions = _normalized_caption_entries(captions, total_duration)
    windows: list[dict] = []
    detected_intro_end = _finite_nonnegative_seconds(intro_end_seconds)
    if (
        enable_intro_video
        and detected_intro_end <= 0
        and intro_end_seconds not in (None, "", 0, 0.0)
    ):
        logger.warning(
            "intro_partition state=disabled reason=invalid_boundary total_duration=%.3f",
            total_duration,
        )
    use_intro = enable_intro_video and detected_intro_end > 0.0
    intro_count = 0
    effective_intro_end = 0.0
    if use_intro:
        try:
            preferred_intro = float(intro_target_seconds)
        except (TypeError, ValueError):
            preferred_intro = FLOW_VIDEO_MIN_SECONDS
        if not math.isfinite(preferred_intro):
            preferred_intro = FLOW_VIDEO_MIN_SECONDS
        requested_intro_end = min(total_duration, detected_intro_end)
        nearby_caption_ends = [
            float(caption["end"])
            for caption in normalized_captions
            if 0 < float(caption["end"]) <= requested_intro_end
        ]
        if nearby_caption_ends:
            nearest_caption_end = max(nearby_caption_ends)
            if requested_intro_end - nearest_caption_end <= 1.0:
                requested_intro_end = nearest_caption_end
        intro_count, effective_intro_end = _choose_intro_video_partition(
            requested_intro_end,
            total_duration,
            preferred_intro,
        )
        logger.info(
            "intro_partition state=ready detected_end=%.3f requested_end=%.3f "
            "effective_end=%.3f clip_count=%s timeline_clip_seconds=%.3f "
            "generation_target_seconds=%.3f total_duration=%.3f",
            detected_intro_end,
            requested_intro_end,
            effective_intro_end,
            intro_count,
            (effective_intro_end / intro_count) if intro_count else 0.0,
            (
                max(
                    FLOW_VIDEO_MIN_SECONDS,
                    min(
                        FLOW_VIDEO_MAX_SECONDS,
                        effective_intro_end / intro_count,
                    ),
                )
                if intro_count
                else 0.0
            ),
            total_duration,
        )

    intro_words: list[list[str]] = [[] for _ in range(intro_count)]
    body_captions: list[dict] = []
    for caption in normalized_captions:
        if intro_count <= 0 or caption["start"] >= effective_intro_end:
            body_captions.append(caption)
            continue
        timed_words = _caption_timed_words(caption)
        remaining_words: list[str] = []
        for word, midpoint in timed_words:
            if midpoint < effective_intro_end:
                position = min(
                    intro_count - 1,
                    max(0, int((midpoint / effective_intro_end) * intro_count)),
                )
                intro_words[position].append(word)
            else:
                remaining_words.append(word)
        if caption["end"] > effective_intro_end and remaining_words:
            body_captions.append(
                {
                    "start": effective_intro_end,
                    "end": caption["end"],
                    "text": " ".join(remaining_words),
                }
            )

    for index in range(intro_count):
        start = effective_intro_end * index / intro_count
        end = effective_intro_end * (index + 1) / intro_count
        windows.append(
            {
                "index": len(windows),
                "start": start,
                "end": end,
                "duration": max(0.1, end - start),
                "transcript": " ".join(intro_words[index]).strip(),
                "is_video": True,
                "media_type": "video",
            }
        )

    cursor = 0
    while cursor < len(body_captions):
        start = max(effective_intro_end, float(body_captions[cursor]["start"]))
        best_end_index = cursor
        best_distance = float("inf")
        scan = cursor
        while scan < len(body_captions):
            candidate_end = min(total_duration, float(body_captions[scan]["end"]))
            candidate_duration = candidate_end - start
            if candidate_duration > maximum_seconds and scan > cursor:
                break
            if candidate_duration >= minimum_seconds:
                distance = abs(candidate_duration - target_seconds)
                sentence_end = bool(re.search(r"[.!?…][\"')\]]?$", body_captions[scan]["text"]))
                score = distance - (2.0 if sentence_end else 0.0)
                if score < best_distance:
                    best_distance = score
                    best_end_index = scan
                if candidate_duration >= target_seconds and sentence_end:
                    break
            elif scan == len(body_captions) - 1:
                best_end_index = scan
            scan += 1
        if best_end_index == cursor and scan > cursor:
            best_end_index = max(cursor, scan - 1)
        end = min(total_duration, float(body_captions[best_end_index]["end"]))
        if best_end_index == len(body_captions) - 1:
            end = max(end, total_duration)
        transcript = re.sub(
            r"\s+",
            " ",
            " ".join(
                item["text"] for item in body_captions[cursor : best_end_index + 1]
            ),
        ).strip()
        windows.append(
            {
                "index": len(windows),
                "start": start,
                "end": end,
                "duration": max(0.1, end - start),
                "transcript": transcript,
                "is_video": False,
                "media_type": "image",
            }
        )
        cursor = best_end_index + 1
    if windows and windows[-1]["end"] < total_duration:
        windows.append(
            {
                "index": len(windows),
                "start": windows[-1]["end"],
                "end": total_duration,
                "duration": total_duration - windows[-1]["end"],
                "transcript": "",
                "is_video": False,
                "media_type": "image",
            }
        )
    for index, window in enumerate(windows):
        start = 0.0 if index == 0 else float(windows[index - 1]["end"])
        end = total_duration if index == len(windows) - 1 else float(window["end"])
        window["start"] = start
        window["end"] = max(start + 0.1, end)
        window["duration"] = window["end"] - start
    return windows


def validate_visual_scene_plan(payload: dict, windows: list[dict]) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("visual_bible"), dict):
        raise VideoProductionError("ChatGPT trả về visual bible không hợp lệ.")
    supplied = payload.get("scenes")
    if not isinstance(supplied, list) or len(supplied) != len(windows):
        raise VideoProductionError("ChatGPT trả về thiếu hoặc thừa cảnh.")
    normalized = []
    seen_prompts: set[str] = set()
    seen_actions: set[str] = set()
    for window, scene in zip(windows, supplied):
        if not isinstance(scene, dict) or int(scene.get("index", -1)) != window["index"]:
            raise VideoProductionError("ChatGPT trả về sai thứ tự scene.")
        prompt = re.sub(r"\s+", " ", str(scene.get("prompt") or "")).strip()
        lowered = prompt.casefold()
        if len(prompt) < 80 or "youtube documentary scene about" in lowered:
            raise VideoProductionError("Prompt cảnh còn chung chung, không đủ chi tiết hình ảnh.")
        prompt_key = normalize_visual_identity(prompt)
        if prompt_key in seen_prompts:
            raise VideoProductionError("Hai cảnh dùng cùng prompt; kế hoạch ảnh bị từ chối.")
        seen_prompts.add(prompt_key)
        action = re.sub(r"\s+", " ", str(scene.get("action") or "")).strip()
        action_key = normalize_visual_identity(action)
        if action_key and action_key in seen_actions:
            raise VideoProductionError(
                "Hai cảnh mô tả cùng một hành động hình ảnh; kế hoạch ảnh bị từ chối."
            )
        if action_key:
            seen_actions.add(action_key)
        normalized.append(
            {
                **window,
                "is_video": window.get("is_video", False),
                "media_type": window.get("media_type", "image"),
                "subject": str(scene.get("subject") or "").strip(),
                "action": action,
                "setting": str(scene.get("setting") or "").strip(),
                "era": str(scene.get("era") or "").strip(),
                "composition": str(scene.get("composition") or "").strip(),
                "lighting": str(scene.get("lighting") or "").strip(),
                "color": str(scene.get("color") or "").strip(),
                "prompt": prompt,
                "primary_reference_id": str(
                    scene.get("primary_reference_id") or ""
                ).strip(),
                "reference_path": str(
                    scene.get("reference_path") or ""
                ).strip(),
            }
        )
    return {"visual_bible": payload["visual_bible"], "scenes": normalized}


def materialize_audio(audio_url: str, video_id: int, request_hash: str) -> Path:
    parsed = urllib.parse.urlparse(str(audio_url or ""))
    filename = Path(parsed.path).name
    if parsed.hostname in {"127.0.0.1", "localhost"} and filename:
        local_path = AUDIO_DIR / filename
        if local_path.is_file():
            return local_path
    target = AUDIO_DIR / f"video_{video_id}_{request_hash[:16]}.mp3"
    if target.is_file() and target.stat().st_size > 0:
        return target
    if parsed.scheme not in {"http", "https"}:
        raise VideoProductionError("Audio URL không hợp lệ để dựng video.")
    temporary = target.with_suffix(".mp3.tmp")
    request = urllib.request.Request(audio_url, headers={"Accept": "audio/mpeg,*/*"})
    total = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(request, timeout=60) as response, temporary.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_AUDIO_BYTES:
                    raise VideoProductionError("Audio vượt giới hạn dung lượng dựng video.")
                output.write(chunk)
        if total == 0:
            raise VideoProductionError("Audio tải về bị rỗng.")
        temporary.replace(target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return target


def _scene_hash(
    video_id: int,
    scene: dict,
    profile: dict | None = None,
    negative_prompt: str = "",
    reference_hash: str = "",
) -> str:
    profile_dict = profile if isinstance(profile, dict) else {}
    image_scene = (
        {key: value for key, value in scene.items() if key != "duration"}
        if isinstance(scene, dict)
        else scene
    )
    payload = json.dumps(
        {
            "video_id": video_id,
            "scene": image_scene,
            "profile_id": profile_dict.get("id", ""),
            "negative_prompt": negative_prompt,
            "reference_hash": reference_hash,
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return _sha256_bytes(payload)


def _legacy_scene_hash(
    video_id: int,
    scene: dict,
    profile: dict | None = None,
    negative_prompt: str = "",
    reference_hash: str = "",
) -> str:
    """Return the pre-duration-policy image hash for cache compatibility."""
    profile_dict = profile if isinstance(profile, dict) else {}
    payload = json.dumps(
        {
            "video_id": video_id,
            "scene": scene,
            "profile_id": profile_dict.get("id", ""),
            "negative_prompt": negative_prompt,
            "reference_hash": reference_hash,
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return _sha256_bytes(payload)


def _scene_video_target_duration(scene: dict, settings: dict | None = None) -> float:
    settings_dict = settings if isinstance(settings, dict) else {}
    for raw_value in (
        scene.get("duration") if isinstance(scene, dict) else None,
        settings_dict.get("intro_scene_target_seconds"),
        8.0,
    ):
        try:
            duration = float(raw_value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration > 0:
            return max(FLOW_VIDEO_MIN_SECONDS, min(FLOW_VIDEO_MAX_SECONDS, duration))
    return FLOW_VIDEO_MIN_SECONDS


def _scene_video_hash(
    video_id: int,
    scene: dict,
    profile: dict | None,
    settings: dict | None,
    negative_prompt: str,
    start_frame_hash: str,
    end_frame_hash: str,
) -> str:
    profile_dict = profile if isinstance(profile, dict) else {}
    settings_dict = settings if isinstance(settings, dict) else {}
    payload = json.dumps(
        {
            "policy_version": VIDEO_PROMPT_POLICY_VERSION,
            "video_id": video_id,
            "scene": scene,
            "profile_id": profile_dict.get("id", ""),
            "target_duration_seconds": round(
                _scene_video_target_duration(scene, settings_dict), 3
            ),
            "negative_prompt": negative_prompt,
            "start_frame_hash": start_frame_hash,
            "end_frame_hash": end_frame_hash,
            "video_model": str(
                settings_dict.get("video_model") or "omni_1_1_flash"
            ),
            "video_aspect_ratio": str(
                settings_dict.get("video_aspect_ratio") or "16:9"
            ),
            "video_output_count": int(
                settings_dict.get("video_output_count") or 1
            ),
            "style_prompt": str(
                settings_dict.get("style_prompt")
                or profile_dict.get("style_prompt")
                or ""
            ),
            "video_style_prompt": str(
                settings_dict.get("video_style_prompt") or ""
            ),
            "video_prompt_template": str(
                settings_dict.get("video_prompt_template") or ""
            ),
            "video_motion_prompt": str(
                settings_dict.get("video_motion_prompt") or ""
            ),
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return _sha256_bytes(payload)


def cleanup_duplicate_scene_artifacts(video_id: int) -> int:
    """Find and remove any cached scene artifacts that have duplicate files or duplicate hashes.
    Ensures that retrying video generation will self-heal and re-generate unique scenes instead of getting stuck."""
    artifacts = list(db.list_video_artifacts(video_id, "scene:")) + list(db.list_video_artifacts(video_id, "scene_video:"))
    seen_hashes: dict[str, str] = {}
    removed_count = 0
    for art in artifacts:
        if art.get("status") in {"queued", "processing"}:
            continue
        art_path = art.get("path")
        p = Path(art_path) if art_path else None
        if not p or not p.is_file() or p.stat().st_size == 0:
            if art.get("id"):
                db.delete_video_artifact(art["id"])
                removed_count += 1
            continue
        try:
            h = _sha256_file(p)
        except Exception:
            continue
        if h in seen_hashes:
            logger.warning(
                "Found duplicate scene artifact (id=%s, type=%s, hash=%s, matches earlier %s). Purging corrupted cache to force regeneration.",
                art.get("id"),
                art.get("artifact_type"),
                h,
                seen_hashes[h],
            )
            if art.get("id"):
                db.delete_video_artifact(art["id"])
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass
            removed_count += 1
        else:
            seen_hashes[h] = art.get("artifact_type")
    return removed_count


def purge_all_scene_artifacts(video_id: int) -> int:
    """Purge all scene artifacts from DB and disk when recreating from scratch."""
    artifacts = list(db.list_video_artifacts(video_id, "scene:")) + list(db.list_video_artifacts(video_id, "scene_video:"))
    removed_count = 0
    for art in artifacts:
        art_path = art.get("path")
        if art_path:
            try:
                Path(art_path).unlink(missing_ok=True)
            except Exception:
                pass
        if art.get("id"):
            db.delete_video_artifact(art["id"])
            removed_count += 1
    logger.info("Purged %d scene artifacts for video %s", removed_count, video_id)
    return removed_count


def purge_scene_artifacts_from_index(video_id: int, from_index: int) -> int:
    """Purge scene artifacts from DB and disk starting from a specific scene index."""
    artifacts = list(db.list_video_artifacts(video_id, "scene:")) + list(db.list_video_artifacts(video_id, "scene_video:"))
    removed_count = 0
    for art in artifacts:
        art_type = str(art.get("artifact_type") or "")
        try:
            idx_str = art_type.split(":", 1)[1]
            scene_idx = int(idx_str)
        except (IndexError, ValueError):
            continue

        if scene_idx >= from_index:
            art_path = art.get("path")
            if art_path:
                try:
                    Path(art_path).unlink(missing_ok=True)
                except Exception:
                    pass
            if art.get("id"):
                db.delete_video_artifact(art["id"])
                removed_count += 1

    # Also purge final MP4 if any, so it will be re-rendered cleanly
    final_mp4 = db.get_latest_video_artifact(video_id, "final_mp4")
    if final_mp4:
        mp4_path = final_mp4.get("path")
        if mp4_path:
            try:
                Path(mp4_path).unlink(missing_ok=True)
            except Exception:
                pass
        if final_mp4.get("id"):
            db.delete_video_artifact(final_mp4["id"])

    # Also purge visual_scene_plan artifact so it will rebuild clean title-free prompts
    scene_plan_art = db.get_latest_video_artifact(video_id, "visual_scene_plan")
    if scene_plan_art:
        plan_path = scene_plan_art.get("path")
        if plan_path:
            try:
                Path(plan_path).unlink(missing_ok=True)
            except Exception:
                pass
        if scene_plan_art.get("id"):
            db.delete_video_artifact(scene_plan_art["id"])

    logger.info(
        "Purged %d scene artifacts for video %s starting from index %d",
        removed_count,
        video_id,
        from_index,
    )
    return removed_count


def purge_intro_video_artifacts(video_id: int, *, keep_successful: bool = True) -> int:
    """Purge ONLY scene_video:* artifacts and flow_media_manifest for intro regeneration,
    leaving all base scene images (scene:*) intact.

    Args:
        video_id: Target video ID.
        keep_successful: If True, retains existing completed scene_video artifacts with valid files
            on disk, purging only failed/missing ones. If False, purges all scene_video artifacts.
    """
    artifacts = list(db.list_video_artifacts(video_id, "scene_video:"))
    removed_count = 0
    for art in artifacts:
        art_path = art.get("path")
        status = str(art.get("status") or "")
        if keep_successful and status == "completed":
            if art_path and Path(art_path).is_file() and Path(art_path).stat().st_size > 1000:
                continue

        if art_path:
            try:
                Path(art_path).unlink(missing_ok=True)
            except Exception:
                pass
        if art.get("id"):
            db.delete_video_artifact(art["id"])
            removed_count += 1

    # Also purge flow_media_manifest and final_mp4 so media will be reconciled/rebuilt
    manifest = db.get_latest_video_artifact(video_id, "flow_media_manifest")
    if manifest:
        man_path = manifest.get("path")
        if man_path:
            try:
                Path(man_path).unlink(missing_ok=True)
            except Exception:
                pass
        if manifest.get("id"):
            db.delete_video_artifact(manifest["id"])

    final_mp4 = db.get_latest_video_artifact(video_id, "final_mp4")
    if final_mp4:
        mp4_path = final_mp4.get("path")
        if mp4_path:
            try:
                Path(mp4_path).unlink(missing_ok=True)
            except Exception:
                pass
        if final_mp4.get("id"):
            db.delete_video_artifact(final_mp4["id"])

    logger.info("Purged %d intro scene_video artifacts for video %s (keep_successful=%s)", removed_count, video_id, keep_successful)
    return removed_count


def purge_video_render_artifacts(video_id: int) -> dict:
    """Purge all rendered MP4/video files from disk and database for a clean re-creation."""
    purged_files: list[str] = []
    purged_artifact_ids: list[int] = []

    # 1. Purge all final_mp4, rendered_video, stock_video artifacts from DB
    all_artifacts = db.list_video_artifacts(video_id)
    for art in all_artifacts:
        art_type = str(art.get("artifact_type") or "")
        if art_type in {"final_mp4", "rendered_video", "stock_video"}:
            art_path = art.get("path")
            if art_path:
                try:
                    p = Path(art_path)
                    if p.is_file():
                        p.unlink(missing_ok=True)
                        purged_files.append(str(p))
                except Exception as e:
                    logger.warning("Error deleting artifact file %s: %s", art_path, e)
            if art.get("id"):
                db.delete_video_artifact(art["id"])
                purged_artifact_ids.append(art["id"])

    # 2. Check disk for any lingering render files matching video_{video_id}_*
    try:
        if RENDERS_DIR.exists():
            for p in RENDERS_DIR.glob(f"video_{video_id}*"):
                if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}:
                    try:
                        p.unlink(missing_ok=True)
                        purged_files.append(str(p))
                    except Exception as e:
                        logger.warning("Error deleting lingering render file %s: %s", p, e)
    except Exception as e:
        logger.warning("Error scanning RENDERS_DIR for video %s: %s", video_id, e)

    # 3. Reset video record render status in DB
    try:
        db.update_video_production(
            video_id,
            render_status="queued",
            production_progress="",
        )
    except Exception:
        pass

    logger.info(
        "Purged render artifacts for video %s: %d DB records, %d physical files",
        video_id,
        len(purged_artifact_ids),
        len(purged_files),
    )
    return {
        "video_id": video_id,
        "purged_artifact_ids": purged_artifact_ids,
        "purged_files": purged_files,
    }


def _sanitize_scene_prompt_for_generation(
    raw_prompt: str,
    *,
    video_title: str = "",
    scene_action: str = "",
    style_prompt: str = "",
) -> str:
    """Sanitize and ensure scene prompt is 100% free of video titles and legacy anchoring."""
    clean = (raw_prompt or "").strip()

    # 1. Strip legacy title-injecting prefixes and patterns
    legacy_patterns = [
        r"(?i)\b(?:scene depiction|cinematic visual illustrating|story visual core|story theme|dramatic opening scene hook for)\s*[:：\-–—]?\s*",
        r"(?i)\bdramatic opening scene hook for\s+[\'\"“«][^\'\"”»]+[\'\"”»]\.?",
        r"(?i)\bopening scene hook for\s+[\'\"“«][^\'\"”»]+[\'\"”»]\.?",
    ]
    for pat in legacy_patterns:
        clean = re.sub(pat, "", clean)

    # 2. If video_title is given and appears in the prompt, strip it completely
    if video_title and len(video_title.strip()) >= 4:
        clean = re.sub(re.escape(video_title.strip()), "", clean, flags=re.IGNORECASE)
        sanitized_title = _sanitize_scene_prompt_context(video_title.strip())
        if sanitized_title and len(sanitized_title) >= 4:
            clean = re.sub(re.escape(sanitized_title), "", clean, flags=re.IGNORECASE)

    # 3. Clean up punctuation artifacts, dangling quotes, double periods, multiple spaces
    clean = re.sub(r"[\'\"“”«»]", "", clean)
    clean = re.sub(r"\s*,\s*,\s*", ", ", clean)
    clean = re.sub(r"\s*\.\s*\.\s*", ". ", clean)
    clean = re.sub(r"\s*:\s*:", ":", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    clean = re.sub(r"^\s*[,.:;\-–—]\s*", "", clean).strip()

    # 4. If prompt became too short or empty, reconstruct from style + scene action
    if len(clean) < 30:
        style = (style_prompt or "").split("\n")[0][:200].strip() or "Cinematic documentary visual style, photorealistic, 8k resolution"
        action = _sanitize_scene_prompt_context(scene_action, max_chars=120)
        action_part = f"Narrative action: {action}. " if action else ""
        clean = (
            f"A cinematic photograph: {style}. "
            f"{action_part}"
            f"16:9 widescreen still photograph, authentic realism, dramatic lighting, clean visual without text."
        )

    # 5. Ensure clean visual without text directive is present
    if "clean visual without text" not in clean.lower() and "without text" not in clean.lower():
        clean = f"{clean.rstrip('. ')}. Clean visual without text."

    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _format_scene_video_prompt(
    raw_prompt: str = "",
    *,
    scene_action: str = "",
    style_prompt: str = "",
    video_style_prompt: str = "",
    video_prompt_template: str = "",
    video_motion_prompt: str = "",
    video_title: str = "",
    duration_seconds: float | None = None,
    has_start_frame: bool = True,
    has_end_frame: bool = False,
) -> str:
    """Format an explicit, generic video generation prompt for Google Flow Agent / Veo."""
    # 1. Determine frame interpolation / animation directive based on attached images
    if has_start_frame and has_end_frame:
        frame_directive = (
            "Generate exactly one 16:9 video, not a still image. "
            "Using the first attached image as the starting frame and "
            "the second attached image as the ending frame, generate a seamless "
            "cinematic video transition from the first frame to the second frame."
        )
    elif has_start_frame:
        frame_directive = (
            "Generate exactly one 16:9 video, not a still image. Using the attached "
            "image as the starting frame, animate it into a cinematic video clip."
        )
    else:
        frame_directive = "Generate exactly one 16:9 high-quality cinematic video clip, not a still image."

    target_duration = _scene_video_target_duration(
        {"duration": duration_seconds},
        None,
    )
    duration_label = f"{target_duration:.3f}".rstrip("0").rstrip(".")
    duration_directive = (
        f"Target duration: approximately {duration_label} seconds. "
        "Maintain continuous motion throughout the full duration."
    )

    # 2. Extract and sanitize action context (completely topic-agnostic)
    raw_action = scene_action or raw_prompt
    raw_action = re.sub(r"(?i)depict a concrete.*?narration\s*[:：]?\s*", "", raw_action)
    raw_action = re.sub(r"(?i)grounded only in this narration\s*[:：]?\s*", "", raw_action)
    action_clean = _sanitize_scene_prompt_context(raw_action, max_chars=140)
    action_directive = f"Scene action: {action_clean}." if action_clean else ""

    # 3. Clean style prompt without still photo keywords
    effective_style = video_style_prompt.strip() if video_style_prompt and video_style_prompt.strip() else (style_prompt or "")
    style_clean = effective_style.split("\n")[0][:180].strip()
    style_clean = re.sub(
        r"(?i)\b(?:still photograph|photography|35mm photography|photo|film still|raw photo|movie still|still photo)\b",
        "cinematic video",
        style_clean,
    )
    style_clean = re.sub(r"\s+", " ", style_clean).strip()
    style_directive = f"Visual style: {style_clean}." if style_clean else "Visual style: cinematic documentary film, atmospheric natural lighting."

    # 4. Cinematic motion and technical specs (generic 100%)


    # 5. Anti-text instruction
    if video_motion_prompt and video_motion_prompt.strip():
        motion_clean = video_motion_prompt.strip()
        motion_clean = motion_clean.replace("{style}", style_clean).replace("{action}", action_clean)
        motion_directive = motion_clean
    else:
        motion_directive = "Motion: smooth cinematic camera movement, natural realistic motion, 4k 24fps high-fidelity video."

    if "without text" in motion_directive.lower() or "without any text" in motion_directive.lower():
        anti_text_directive = ""
    else:
        anti_text_directive = "Clean video without any text, letters, watermark, or subtitles."

    if video_prompt_template and video_prompt_template.strip():
        custom_video = video_prompt_template.strip()
        has_duration_placeholder = "{duration_seconds}" in custom_video
        custom_video = (
            custom_video
            .replace("{frame_directive}", frame_directive)
            .replace("{action}", action_clean)
            .replace("{style}", style_clean)
            .replace("{motion}", motion_directive)
            .replace("{duration_seconds}", duration_label)
        )
        if not has_duration_placeholder:
            custom_video = f"{custom_video} {duration_directive}"
        full_video_prompt = re.sub(r"\s+", " ", custom_video).strip()
    else:
        full_video_prompt = (
            f"{frame_directive} {action_directive} {style_directive} "
            f"{motion_directive} {duration_directive} {anti_text_directive}"
        )
    full_video_prompt = re.sub(r"\s+", " ", full_video_prompt).strip()
    return full_video_prompt


def _flow_mock_enabled() -> bool:
    return (
        os.environ.get("YOUTUBE_UPLOAD", "true") == "false"
        or os.environ.get("FLOW_MOCK_GENERATION", "false") == "true"
    )


@asynccontextmanager
async def _flow_worker_session(
    video_id: int,
    *,
    force_new_project: bool = False,
    force_new_flow_project: bool = False,
):
    """Open one Playwright/CDP connection for a complete scene generation batch."""
    if _flow_mock_enabled():
        yield None
        return

    from playwright.async_api import async_playwright
    from nexus_engine.services import google_flow_browser_service
    from nexus_engine.services.google_flow_worker import GoogleFlowWorker, FlowUiStateError

    try:
        usage_lease = await asyncio.to_thread(
            google_flow_browser_service.acquire_browser_service
        )
    except Exception as exc:
        raise VideoProductionError(
            f"Browser Google Flow chưa khởi động được: {exc}"
        ) from exc

    try:
        endpoint = google_flow_browser_service.get_browser_service_endpoint()
        if not endpoint:
            raise VideoProductionError("Browser Google Flow chưa kết nối được.")

        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.connect_over_cdp(endpoint)
                disconnected = {"value": False}
                browser.on(
                    "disconnected",
                    lambda: disconnected.__setitem__("value", True),
                )
                if not browser.contexts:
                    raise VideoProductionError(
                        "Google Flow browser không có context đang hoạt động."
                    )
                context = browser.contexts[0]
                try:
                    await google_flow_browser_service.keep_attached_browser_hidden(
                        browser,
                        context,
                    )
                except Exception as exc:
                    logger.warning(
                        "Could not hide Google Flow worker window: %s",
                        security_logging.redact_sensitive(exc),
                    )
                page = next(
                    (
                        candidate for candidate in context.pages
                        if "flow.google.com" in str(candidate.url or "").lower()
                        or "labs.google" in str(candidate.url or "").lower()
                    ),
                    None,
                )
                if page is None:
                    page = context.pages[0] if context.pages else await context.new_page()

                worker = GoogleFlowWorker(page)
                worker.video_id = video_id
                project_record = db.get_flow_project(video_id) or {}
                reset_requested = bool(project_record.get("reset_requested"))
                mapped_url = str(project_record.get("project_url") or "").strip()
                if (
                    mapped_url
                    and not force_new_project
                    and not force_new_flow_project
                    and not reset_requested
                    and re.match(r"^https://(?:flow\.google\.com|labs\.google)/project/", mapped_url)
                ):
                    try:
                        await page.goto(
                            mapped_url,
                            wait_until="domcontentloaded",
                            timeout=30000,
                        )
                    except Exception as exc:
                        if disconnected["value"]:
                            raise
                        logger.warning(
                            "Could not open mapped Flow project for video %s: %s",
                            video_id,
                            security_logging.redact_sensitive(exc),
                        )
                project_url = await worker.ensure_project(
                    f"nexus_{video_id}",
                    force_new=bool(
                        force_new_project or force_new_flow_project or reset_requested
                    ),
                )
                db.upsert_flow_project(
                    video_id,
                    worker._project_id(),
                    str(project_url or page.url or ""),
                )
                yield worker
        except Exception as exc:
            if _is_playwright_cdp_disconnect(exc):
                raise FlowUiStateError(
                    "Mất kết nối CDP tới Google Flow; checkpoint đã được giữ để tự thử lại.",
                    reason_code="flow_cdp_disconnected",
                ) from exc
            raise
    finally:
        usage_lease.close()


def _log_scene_generation(
    *,
    video_id: int,
    scene_index: int,
    media_type: str,
    state: str,
    attempt: int,
    started_at: float,
    detail: str = "",
) -> None:
    logger.info(
        "flow_scene video_id=%s scene=%s media=%s state=%s attempt=%s elapsed=%.2f detail=%s",
        video_id,
        scene_index,
        media_type,
        state,
        attempt,
        max(0.0, time.monotonic() - started_at),
        detail,
    )


async def _generate_scene_image_async(
    *,
    video_id: int,
    scene: dict,
    scene_count: int,
    profile: dict,
    settings: dict,
    reference_path: Path | None,
    reference_id: str,
    progress,
    cancel_check,
    worker,
    existing_hashes: set[str] | None = None,
    existing_perceptual_hashes: list[ImagePerceptualFingerprint] | None = None,
    force_new_project: bool = False,
    force_new_flow_project: bool = False,
    submit_only: bool = False,
    artifact_snapshot: dict[str, dict] | None = None,
    reindex_candidates: list[dict] | None = None,
    reference_hash_cache: dict[tuple[str, int, int], str] | None = None,
    validation_counters: dict[str, int] | None = None,
    return_validation: bool = False,
) -> Path | ValidatedImageArtifact:
    from nexus_engine.services.google_flow_worker import (
        FlowCreditExhausted,
        FlowGenerationError,
        FlowGenerationTimeout,
        FlowImageCreditExhausted,
        FlowImageNeedsAttention,
        FlowImagePending,
        FlowRateLimitError,
        FlowUiStateError,
    )

    negative_prompt = str(settings.get("avoid_prompt") or settings.get("negative_prompt") or "")
    fixed_seed = int(_sha256_bytes(str(video_id).encode("utf-8"))[:15], 16)
    cancel_check()
    reference_hash = _cached_reference_hash(reference_path, reference_hash_cache)
    content_hash = _scene_hash(
        video_id, scene, profile, negative_prompt, reference_hash
    )
    artifact_type = f"scene:{scene['index']}"
    existing = (
        artifact_snapshot.get(artifact_type)
        if artifact_snapshot is not None
        else db.get_latest_video_artifact(video_id, artifact_type)
    )
    reusable = (
        _resolve_reusable_scene_image_artifact(
            video_id=video_id,
            scene=scene,
            profile=profile,
            negative_prompt=negative_prompt,
            reference_hash=reference_hash,
            preferred_artifact=existing,
            reindex_candidates=reindex_candidates,
            counters=validation_counters,
        )
        if not force_new_project
        else None
    )
    if reusable is not None:
        existing, validated = reusable
        if artifact_snapshot is not None:
            artifact_snapshot[artifact_type] = existing
    else:
        validated = None
    existing_metadata = existing.get("metadata", {}) if existing else {}
    cache_matches_plan = bool(
        existing and existing.get("content_hash") == content_hash
    )
    if existing and reusable is None and not cache_matches_plan:
        logger.info(
            "Ignoring stale scene cache for video=%s scene=%s: expected=%s actual=%s",
            video_id,
            scene.get("index"),
            content_hash,
            existing.get("content_hash"),
        )
    if (
        not force_new_project
        and reusable is not None
        and existing is not None
        and validated is not None
    ):
        artifact_path = validated.path
        art_hash = validated.sha256
        art_fingerprint = validated.fingerprint
        is_exact_duplicate = bool(
            existing_hashes is not None and art_hash in existing_hashes
        )
        is_visual_duplicate = _matches_existing_perceptual_fingerprint(
            art_fingerprint,
            existing_perceptual_hashes,
        )
        if is_exact_duplicate or is_visual_duplicate:
            logger.warning(
                "Cached artifact %s for scene %s duplicates an earlier scene (%s). Purging cache and regenerating.",
                existing.get("id"),
                scene.get("index"),
                "exact" if is_exact_duplicate else "perceptual",
            )
            if existing.get("id"):
                db.delete_video_artifact(existing["id"])
            try:
                artifact_path.unlink(missing_ok=True)
            except Exception:
                pass
        else:
            if worker is not None and hasattr(worker, "register_video_frame_metadata"):
                worker.register_video_frame_metadata(
                    artifact_path,
                    existing.get("metadata") or {},
                )
            return validated if return_validation else artifact_path

    target = SCENES_DIR / f"{video_id}_{scene['index']}_{content_hash[:8]}.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    receipt = existing_metadata.get("flow_receipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    existing_intent = existing_metadata.get("flow_submission_intent")
    existing_intent = existing_intent if isinstance(existing_intent, dict) else {}
    is_reconciliation_checkpoint = bool(
        not force_new_project
        and existing
        and existing.get("content_hash") == content_hash
        and existing.get("status") == "queued"
        and receipt.get("request_key")
    )
    is_intent_reconciliation = bool(
        not force_new_project
        and existing
        and existing.get("content_hash") == content_hash
        and existing.get("status") == "processing"
        and existing_intent.get("request_key")
        and existing_intent.get("prompt_hash") == content_hash
    )
    is_legacy_processing_checkpoint = bool(
        not force_new_project
        and existing
        and existing.get("content_hash") == content_hash
        and existing.get("status") == "processing"
        and not existing_intent.get("request_key")
    )
    uses_legacy_prompt_reconciliation = bool(
        existing_metadata.get("legacy_prompt_reconciliation")
    )
    retry_wait_remaining = 0.0
    if (
        not force_new_project
        and existing
        and existing.get("content_hash") == content_hash
        and existing.get("status") == "retry_wait"
    ):
        retry_wait_remaining = _seconds_until(existing_metadata.get("next_retry_at"))
        if retry_wait_remaining > 0:
            raise FlowImagePending(
                "Ảnh đang chờ lượt tự thử lại theo backoff.",
                reason_code="flow_image_retry_wait",
                retry_delay_seconds=retry_wait_remaining,
                pending_image_scene_indices=[int(scene.get("index", 0))],
            )
    terminal_reason = str(existing_metadata.get("reason_code") or "")
    if (
        not force_new_project
        and not force_new_flow_project
        and existing
        and existing.get("content_hash") == content_hash
        and existing.get("status") == "failed"
        and (
            existing_metadata.get("terminal") is True
            or terminal_reason == "flow_max_attempts_exceeded"
        )
    ):
        cached_err = str(existing_metadata.get("error") or "").strip()
        raise FlowImageNeedsAttention(
            cached_err or f"Cảnh {scene.get('index', 0) + 1} đã thất bại và đạt giới hạn thử lại.",
            reason_code=terminal_reason or "flow_image_needs_attention",
        )

    manual_retry_epoch = _bounded_non_negative_int(
        existing_metadata.get("manual_retry_epoch")
    )
    legacy_submission_count = _bounded_non_negative_int(
        existing_metadata.get("generation_attempt")
    )
    submission_count = _bounded_non_negative_int(
        existing_metadata.get("submission_count"),
        legacy_submission_count,
    )
    if "submission_count" not in existing_metadata:
        submission_count = legacy_submission_count
    submission_count_total = _bounded_non_negative_int(
        existing_metadata.get("submission_count_total"),
        submission_count,
    )
    if "submission_count_total" not in existing_metadata:
        submission_count_total = submission_count
    if force_new_flow_project:
        submission_count = 0
    request_key = (
        str(
            receipt.get("request_key")
            if is_reconciliation_checkpoint
            else existing_intent.get("request_key")
        )
        if is_reconciliation_checkpoint or is_intent_reconciliation
        else secrets.token_hex(10)
    )
    pending_expired = bool(
        is_reconciliation_checkpoint
        and _seconds_until(receipt.get("deadline_at")) <= 0
    )
    checkpoint_metadata = {
        **existing_metadata,
        **scene,
        "seed": fixed_seed,
        "manual_retry_epoch": manual_retry_epoch,
        "submission_count": submission_count,
        "submission_count_total": submission_count_total,
        "generation_attempt": submission_count,
        "reference_id": reference_id,
        "reference_hash": reference_hash,
    }
    reserved_request_key = request_key if (
        is_reconciliation_checkpoint or is_intent_reconciliation
    ) else ""
    if not reserved_request_key:
        try:
            checkpoint_metadata, submission_count = _reserve_flow_image_submission(
                checkpoint_metadata
            )
        except FlowImageNeedsAttention as exc:
            error_msg = (
                f"Cảnh {scene.get('index', 0) + 1} thất bại sau "
                f"{MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS} lượt gửi Google Flow."
            )
            terminal_metadata = _flow_failure_metadata(
                {**checkpoint_metadata, **scene},
                error_msg,
                stage="max_attempts_exceeded",
                reason_code="flow_max_attempts_exceeded",
            )
            terminal_metadata["terminal"] = True
            db.upsert_video_artifact(
                video_id=video_id,
                artifact_type=artifact_type,
                path=str(target),
                content_hash=content_hash,
                status="failed",
                mime_type="image/png",
                metadata=terminal_metadata,
            )
            raise FlowImageNeedsAttention(
                error_msg,
                reason_code="flow_max_attempts_exceeded",
            ) from exc
        reserved_request_key = request_key
    generation_attempt = max(1, submission_count)
    checkpoint_metadata["flow_submission_intent"] = {
        "request_key": request_key,
        "prompt_hash": content_hash,
        "attempt": generation_attempt,
        "started_at": str(
            existing_intent.get("started_at")
            or dt.datetime.now(dt.timezone.utc).isoformat()
        ),
    }
    
    started_at = time.monotonic()
    progress(
        f"Đang xử lý ảnh cho scene {scene['index'] + 1}/{scene_count} bằng Google Flow",
        f"generating_flow_image {scene['index'] + 1}/{scene_count}",
    )

    db.upsert_video_artifact(
        video_id=video_id,
        artifact_type=artifact_type,
        path=str(target),
        content_hash=content_hash,
        status="processing",
        mime_type="image/png",
        metadata=checkpoint_metadata,
    )

    flow_frame_metadata: dict[str, str] = {}
    perceptual_duplicate_retries = 0
    safe_prompt_used = bool(existing_metadata.get("safe_prompt_used"))
    target_validation: ValidatedImageArtifact | None = None
    try:
        if _flow_mock_enabled():
            from PIL import Image

            c1 = (int(scene.get("index", 0)) * 37 + 40) % 256
            c2 = (int(scene.get("index", 0)) * 73 + 80) % 256
            c3 = (int(scene.get("index", 0)) * 109 + 120) % 256
            Image.new("RGB", (TARGET_WIDTH, TARGET_HEIGHT), color=(c1, c2, c3)).save(target)
        else:
            if worker is None:
                raise VideoProductionError("Google Flow worker chưa được khởi tạo.")

            video_rec = db.get_video(video_id) or {}
            video_title = str(video_rec.get("title") or video_rec.get("generated_title") or "")
            scene_action = str(scene.get("action") or scene.get("transcript") or "")
            style_str = str(settings.get("style_prompt") or profile.get("style_prompt") or "")
            clean_prompt = _sanitize_scene_prompt_for_generation(
                scene.get("prompt", ""),
                video_title=video_title,
                scene_action=scene_action,
                style_prompt=style_str,
            )
            refs = [reference_id] if reference_id else []
            reference_paths = (
                {reference_id: str(reference_path)}
                if reference_id and reference_path
                else {}
            )

            concise_style = (
                style_str.split("\n")[0][:200].strip()
                if style_str
                else "Cinematic documentary visual style, photorealistic, 8k resolution"
            )
            clean_action = _sanitize_scene_prompt_context(scene_action, max_chars=120)
            context_desc = f"Narrative action: {clean_action}. " if clean_action else ""
            safe_prompt = (
                f"A cinematic still photograph: {concise_style}. "
                f"{context_desc}"
                "16:9 widescreen still photograph, authentic realism, "
                "dramatic atmospheric lighting, clean visual without text."
            ).replace("  ", " ").strip()

            image_settings = {
                "model": str(settings.get("model") or "nano_banana_2_1"),
                "aspect_ratio": str(settings.get("aspect_ratio") or "16:9"),
                "output_count": int(settings.get("output_count") or 1),
            }
            for _duplicate_round in range(MAX_PERCEPTUAL_DUPLICATE_RETRIES + 1):
                if request_key != reserved_request_key:
                    checkpoint_metadata, submission_count = _reserve_flow_image_submission(
                        checkpoint_metadata
                    )
                    generation_attempt = max(1, submission_count)
                    reserved_request_key = request_key
                raw_base_prompt = safe_prompt if safe_prompt_used else clean_prompt
                base_generation_prompt = _build_manual_recovery_prompt(
                    raw_base_prompt,
                    scene,
                    manual_retry_epoch,
                )
                generation_prompt = (
                    base_generation_prompt
                    if perceptual_duplicate_retries == 0
                    else _build_perceptual_retry_prompt(
                        base_generation_prompt,
                        scene,
                        perceptual_duplicate_retries,
                    )
                )
                current_intent = checkpoint_metadata.get("flow_submission_intent")
                if not isinstance(current_intent, dict) or current_intent.get("request_key") != request_key:
                    checkpoint_metadata["flow_submission_intent"] = {
                        "request_key": request_key,
                        "prompt_hash": content_hash,
                        "attempt": generation_attempt,
                        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    }
                db.upsert_video_artifact(
                    video_id=video_id,
                    artifact_type=artifact_type,
                    path=str(target),
                    content_hash=content_hash,
                    status="processing",
                    mime_type="image/png",
                    metadata=checkpoint_metadata,
                )
                _log_scene_generation(
                    video_id=video_id,
                    scene_index=int(scene.get("index", 0)),
                    media_type="image",
                    state=(
                        "submitted"
                        if perceptual_duplicate_retries == 0
                        else "retry_visual_duplicate"
                    ),
                    attempt=perceptual_duplicate_retries + 1,
                    started_at=started_at,
                )
                try:
                    asset_url = await worker.generate_scene(
                        generation_prompt,
                        negative_prompt,
                        refs,
                        reference_paths,
                        scene_index=int(scene.get("index", 0)),
                        scene_count=scene_count,
                        image_settings=image_settings,
                        request_key=request_key,
                        reconcile_only=is_reconciliation_checkpoint,
                        check_late_result=(
                            is_reconciliation_checkpoint
                            or is_intent_reconciliation
                            or is_legacy_processing_checkpoint
                        ),
                        include_legacy_prompt=(
                            is_legacy_processing_checkpoint
                            or uses_legacy_prompt_reconciliation
                        ),
                        submit_if_prompt_missing=(
                            is_intent_reconciliation
                            or is_legacy_processing_checkpoint
                        ),
                        submit_only=submit_only,
                        request_attempt=generation_attempt,
                        deadline_seconds=FLOW_IMAGE_RECONCILIATION_TTL_SECONDS,
                    )
                except FlowGenerationError as first_error:
                    if isinstance(first_error, (FlowCreditExhausted, FlowRateLimitError)):
                        raise
                    if safe_prompt_used:
                        raise
                    logger.warning(
                        "Flow explicitly rejected scene %d (%s). Retrying once with a safe prompt.",
                        scene.get("index", 0),
                        first_error,
                    )
                    fallback_prompt = (
                        _build_manual_recovery_prompt(
                            safe_prompt,
                            scene,
                            manual_retry_epoch,
                        )
                        if perceptual_duplicate_retries == 0
                        else _build_perceptual_retry_prompt(
                            _build_manual_recovery_prompt(
                                safe_prompt,
                                scene,
                                manual_retry_epoch,
                            ),
                            scene,
                            perceptual_duplicate_retries,
                        )
                    )
                    safe_prompt_used = True
                    checkpoint_metadata["safe_prompt_used"] = True
                    request_key = secrets.token_hex(10)
                    checkpoint_metadata, submission_count = _reserve_flow_image_submission(
                        checkpoint_metadata
                    )
                    generation_attempt = max(1, submission_count)
                    reserved_request_key = request_key
                    checkpoint_metadata["flow_submission_intent"] = {
                        "request_key": request_key,
                        "prompt_hash": content_hash,
                        "attempt": generation_attempt,
                        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    }
                    db.upsert_video_artifact(
                        video_id=video_id,
                        artifact_type=artifact_type,
                        path=str(target),
                        content_hash=content_hash,
                        status="processing",
                        mime_type="image/png",
                        metadata=checkpoint_metadata,
                    )
                    _log_scene_generation(
                        video_id=video_id,
                        scene_index=int(scene.get("index", 0)),
                        media_type="image",
                        state="retry_explicit_error",
                        attempt=perceptual_duplicate_retries + 1,
                        started_at=started_at,
                        detail=str(first_error),
                    )
                    asset_url = await worker.generate_scene(
                        fallback_prompt,
                        negative_prompt,
                        refs,
                        reference_paths,
                        scene_index=int(scene.get("index", 0)),
                        scene_count=scene_count,
                        image_settings=image_settings,
                        request_key=request_key,
                        check_late_result=False,
                        include_legacy_prompt=False,
                        submit_only=submit_only,
                        request_attempt=generation_attempt,
                        deadline_seconds=FLOW_IMAGE_RECONCILIATION_TTL_SECONDS,
                    )

                await worker.download_image(asset_url, str(target))
                if not target.exists() or target.stat().st_size == 0:
                    raise RuntimeError(
                        f"Ảnh tạo từ Google Flow không hợp lệ hoặc rỗng: {target}"
                    )

                target_validation = _validate_image_file(target)
                target_hash = target_validation.sha256
                target_fingerprint = target_validation.fingerprint
                is_exact_duplicate = bool(
                    existing_hashes is not None and target_hash in existing_hashes
                )
                is_visual_duplicate = _matches_existing_perceptual_fingerprint(
                    target_fingerprint,
                    existing_perceptual_hashes,
                )
                if not is_exact_duplicate and not is_visual_duplicate:
                    break
                if perceptual_duplicate_retries >= MAX_PERCEPTUAL_DUPLICATE_RETRIES:
                    raise SceneVisualDuplicateError(
                        f"Ảnh cảnh {scene.get('index', 0) + 1} vẫn giống cảnh trước "
                        f"sau {MAX_PERCEPTUAL_DUPLICATE_RETRIES} lần tạo lại."
                    )

                perceptual_duplicate_retries += 1
                is_reconciliation_checkpoint = False
                is_intent_reconciliation = False
                is_legacy_processing_checkpoint = False
                request_key = secrets.token_hex(10)
                target_validation = None
                target.unlink(missing_ok=True)
                logger.warning(
                    "Generated scene %s duplicates an earlier scene (%s); retrying with a different composition (%s/%s).",
                    scene.get("index", 0),
                    "exact" if is_exact_duplicate else "perceptual",
                    perceptual_duplicate_retries,
                    MAX_PERCEPTUAL_DUPLICATE_RETRIES,
                )
                progress(
                    f"Ảnh cảnh {scene['index'] + 1} giống cảnh trước; đang đổi bố cục và tạo lại",
                    "retrying_visual_duplicate",
                )

            if hasattr(worker, "register_generated_video_frame"):
                registered_frame = worker.register_generated_video_frame(
                    target,
                    asset_url,
                )
                if isinstance(registered_frame, dict):
                    flow_frame_metadata = registered_frame

        if target_validation is None:
            target_validation = _validate_image_file(target)
        target_hash = target_validation.sha256
        target_fingerprint = target_validation.fingerprint
        if existing_hashes is not None and target_hash in existing_hashes:
            raise SceneVisualDuplicateError(
                "Tạo ảnh trùng hệt cảnh trước; dừng để tránh video lặp ảnh."
            )
        if _matches_existing_perceptual_fingerprint(
            target_fingerprint,
            existing_perceptual_hashes,
        ):
            raise SceneVisualDuplicateError(
                "Tạo ảnh quá giống cảnh trước; dừng để tránh video lặp ảnh."
            )
    except FlowImagePending as exc:
        if pending_expired:
            await _best_effort_cancel_flow_request(worker, request_key)
            db.upsert_video_artifact(
                video_id=video_id,
                artifact_type=artifact_type,
                path=str(target),
                content_hash=content_hash,
                status="queued",
                mime_type="image/png",
                metadata={
                    **checkpoint_metadata,
                    "flow_receipt": None,
                    "flow_submission_intent": None,
                    "reason_code": "flow_request_expired",
                },
            )
            raise FlowGenerationTimeout(
                "Google Flow không trả về ảnh gắn đúng request trước thời hạn 10 phút."
            )
        pending_receipt = dict(exc.receipt or {})
        if not pending_receipt and hasattr(worker, "get_last_generation_receipt"):
            worker_receipt = worker.get_last_generation_receipt()
            if isinstance(worker_receipt, dict):
                pending_receipt = dict(worker_receipt)
        if not pending_receipt and receipt and receipt.get("submitted_at"):
            pending_receipt = dict(receipt)
        elif not pending_receipt:
            pending_receipt = _fallback_flow_receipt(
                request_key=request_key,
                media_type="image",
                scene_index=int(scene.get("index", 0)),
                project_id="",
                prompt_hash=content_hash,
                frame_hashes=[],
                attempt=generation_attempt,
                deadline_seconds=FLOW_IMAGE_RECONCILIATION_TTL_SECONDS,
            )
        queued_since = str(
            pending_receipt.get("submitted_at")
            or existing_metadata.get("queued_since")
            or db.utc_now()
        )
        next_retry_at = (
            dt.datetime.now(dt.timezone.utc)
            + dt.timedelta(seconds=FLOW_MEDIA_RECONCILIATION_POLL_SECONDS)
        ).isoformat()
        previous_poll_count = _bounded_non_negative_int(
            existing_metadata.get("reconciliation_poll_count")
        )
        reconciliation_poll_count = previous_poll_count + (
            1
            if (
                is_reconciliation_checkpoint
                or is_intent_reconciliation
                or is_legacy_processing_checkpoint
            )
            else 0
        )
        db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(target),
            content_hash=content_hash,
            status="queued",
            mime_type="image/png",
            metadata={
                **checkpoint_metadata,
                "flow_receipt": pending_receipt or receipt,
                "queued_since": queued_since,
                "next_retry_at": next_retry_at,
                "reconciliation_poll_count": reconciliation_poll_count,
                "reason_code": str(exc.reason_code or "flow_image_pending"),
                "terminal": False,
                "legacy_prompt_reconciliation": bool(
                    uses_legacy_prompt_reconciliation
                    or (
                        is_legacy_processing_checkpoint
                        and str(exc.reason_code or "")
                        in {
                            "flow_image_prompt_pending",
                            "flow_image_history_scan_failed",
                        }
                    )
                ),
            },
        )
        exc.queued_since = queued_since
        exc.next_retry_at = next_retry_at
        exc.reconciliation_poll_count = reconciliation_poll_count
        exc.retry_delay_seconds = FLOW_MEDIA_RECONCILIATION_POLL_SECONDS
        exc.pending_image_scene_indices = [int(scene.get("index", 0))]
        raise
    except Exception as exc:
        if _is_playwright_cdp_disconnect(exc):
            exc = FlowUiStateError(
                "Mất kết nối CDP tới Google Flow; checkpoint đã được giữ để tự thử lại.",
                reason_code="flow_cdp_disconnected",
            )
        if isinstance(exc, FlowRateLimitError):
            rate_limit_retry_count = _bounded_non_negative_int(
                existing_metadata.get("rate_limit_retry_count")
            )
            rate_limit_meta = dict(checkpoint_metadata)
            if (
                not is_reconciliation_checkpoint
                and not is_intent_reconciliation
                and _bounded_non_negative_int(rate_limit_meta.get("submission_count")) > 0
            ):
                refunded = _bounded_non_negative_int(rate_limit_meta.get("submission_count")) - 1
                rate_limit_meta["submission_count"] = refunded
                rate_limit_meta["generation_attempt"] = refunded
            rate_limit_meta["flow_receipt"] = None
            rate_limit_meta["flow_submission_intent"] = None
            if rate_limit_retry_count < len(FLOW_IMAGE_RATE_LIMIT_RETRY_DELAYS_SECONDS):
                retry_delay = FLOW_IMAGE_RATE_LIMIT_RETRY_DELAYS_SECONDS[
                    rate_limit_retry_count
                ]
                next_retry_at = (
                    dt.datetime.now(dt.timezone.utc)
                    + dt.timedelta(seconds=retry_delay)
                ).isoformat()
                rate_limit_meta = _flow_failure_metadata(
                    rate_limit_meta,
                    exc,
                    stage="rate_limit",
                    reason_code="flow_rate_limit",
                )
                rate_limit_meta.update(
                    {
                        "rate_limit_retry_count": rate_limit_retry_count + 1,
                        "next_retry_at": next_retry_at,
                        "terminal": False,
                    }
                )
                db.upsert_video_artifact(
                    video_id=video_id,
                    artifact_type=artifact_type,
                    path=str(target),
                    content_hash=content_hash,
                    status="retry_wait",
                    mime_type="image/png",
                    metadata=rate_limit_meta,
                )
                raise FlowImagePending(
                    f"Google Flow yêu cầu gửi chậm lại; sẽ tự thử lại sau {int(retry_delay)}s.",
                    reason_code="flow_image_rate_limit_wait",
                    next_retry_at=next_retry_at,
                    retry_delay_seconds=retry_delay,
                    pending_image_scene_indices=[int(scene.get("index", 0))],
                ) from exc
            exc = FlowImageNeedsAttention(
                f"Ảnh cảnh {int(scene.get('index', 0)) + 1} gặp giới hạn tốc độ gửi Google Flow "
                f"({len(FLOW_IMAGE_RATE_LIMIT_RETRY_DELAYS_SECONDS)} lần liên tiếp): "
                f"{security_logging.redact_sensitive(exc)}",
                reason_code="flow_rate_limit",
            )
        transient_error_names = {
            "FlowAgentStalledError",
            "FlowGenerationStartError",
            "FlowGenerationTimeout",
            "FlowResultMissingError",
            "FlowSubmissionError",
            "FlowUiStateError",
        }
        terminal_exc: Exception = exc
        original_reason_code = _safe_reason_code(exc)
        if type(exc).__name__ in transient_error_names:
            transient_retry_count = int(
                existing_metadata.get("transient_retry_count") or 0
            )
            if transient_retry_count < len(FLOW_IMAGE_TRANSIENT_RETRY_DELAYS_SECONDS):
                retry_delay = FLOW_IMAGE_TRANSIENT_RETRY_DELAYS_SECONDS[
                    transient_retry_count
                ]
                next_retry_at = (
                    dt.datetime.now(dt.timezone.utc)
                    + dt.timedelta(seconds=retry_delay)
                ).isoformat()
                transient_stage = {
                    "FlowGenerationStartError": "generation_start",
                    "FlowGenerationTimeout": "generation_timeout",
                    "FlowAgentStalledError": "generation_timeout",
                    "FlowResultMissingError": "result_missing",
                    "FlowSubmissionError": "submit",
                    "FlowUiStateError": "ui_state",
                }.get(type(exc).__name__, "image_generation")
                transient_metadata = _flow_failure_metadata(
                    checkpoint_metadata,
                    exc,
                    stage=transient_stage,
                    reason_code=original_reason_code,
                )
                transient_metadata.update(
                    {
                        "transient_retry_count": transient_retry_count + 1,
                        "next_retry_at": next_retry_at,
                        "terminal": False,
                    }
                )
                db.upsert_video_artifact(
                    video_id=video_id,
                    artifact_type=artifact_type,
                    path=str(target),
                    content_hash=content_hash,
                    status="retry_wait",
                    mime_type="image/png",
                    metadata=transient_metadata,
                )
                raise FlowImagePending(
                    "Lỗi Flow tạm thời; ảnh sẽ tự thử lại theo backoff.",
                    reason_code="flow_image_retry_wait",
                    next_retry_at=next_retry_at,
                    retry_delay_seconds=retry_delay,
                    pending_image_scene_indices=[int(scene.get("index", 0))],
                ) from exc
            terminal_exc = FlowImageNeedsAttention(
                f"Ảnh cảnh {int(scene.get('index', 0)) + 1} đã hết 3 lượt tự thử lại: "
                f"{security_logging.redact_sensitive(exc)}",
                reason_code=original_reason_code,
            )
        failure_stage_by_error = {
            "FlowAgentInteractionError": "agent_interaction",
            "FlowSubmissionError": "submit",
            "FlowGenerationStartError": "generation_start",
            "FlowGenerationTimeout": "generation_timeout",
            "FlowAgentStalledError": "generation_timeout",
            "FlowResultMissingError": "result_missing",
            "FlowInvalidOutputError": "invalid_output",
            "ReferenceAttachmentError": "reference",
            "FlowUiStateError": "ui_state",
            "SceneVisualDuplicateError": "visual_duplicate",
        }
        failure_stage = failure_stage_by_error.get(
            type(exc).__name__,
            "image_generation",
        )
        if original_reason_code == "flow_max_attempts_exceeded":
            failure_stage = "max_attempts_exceeded"
        terminal = isinstance(terminal_exc, FlowImageNeedsAttention) or (
            _bounded_non_negative_int(checkpoint_metadata.get("submission_count"))
            >= MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS
        )
        if terminal and not isinstance(terminal_exc, FlowImageNeedsAttention):
            terminal_exc = FlowImageNeedsAttention(
                f"Cảnh {int(scene.get('index', 0)) + 1} thất bại sau "
                f"{MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS} lượt gửi Google Flow: "
                f"{security_logging.redact_sensitive(exc)}",
                reason_code="flow_max_attempts_exceeded",
            )
            original_reason_code = "flow_max_attempts_exceeded"
            failure_stage = "max_attempts_exceeded"
        try:
            target.unlink(missing_ok=True)
        except Exception:
            pass
        failed_metadata = _flow_failure_metadata(
            {
                **checkpoint_metadata,
                **scene,
                "perceptual_duplicate_retries": perceptual_duplicate_retries,
                "safe_prompt_used": safe_prompt_used,
                "reference_id": reference_id,
                "reference_hash": reference_hash,
            },
            exc,
            stage=failure_stage,
            reason_code=(
                str(getattr(terminal_exc, "reason_code", "") or "")
                or original_reason_code
            ),
        )
        failed_metadata["error"] = security_logging.redact_sensitive(terminal_exc)
        failed_metadata["terminal"] = terminal
        db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(target),
            content_hash=content_hash,
            status="failed",
            mime_type="image/png",
            metadata=failed_metadata,
        )
        _log_scene_generation(
            video_id=video_id,
            scene_index=int(scene.get("index", 0)),
            media_type="image",
            state="failed",
            attempt=generation_attempt,
            started_at=started_at,
            detail=security_logging.redact_sensitive(terminal_exc),
        )
        raise terminal_exc

    progress(f"Đã tải ảnh {scene['index'] + 1}/{scene_count}", "downloading_flow_image")
    db.upsert_video_artifact(
        video_id=video_id,
        artifact_type=artifact_type,
        path=str(target),
        content_hash=content_hash,
        status="completed",
        mime_type="image/png",
        size_bytes=target_validation.size_bytes,
        width=target_validation.width,
        height=target_validation.height,
        metadata={
            **checkpoint_metadata,
            **scene,
            "generation_attempt": generation_attempt,
            "submission_count": _bounded_non_negative_int(
                checkpoint_metadata.get("submission_count")
            ),
            "submission_count_total": _bounded_non_negative_int(
                checkpoint_metadata.get("submission_count_total")
            ),
            "manual_retry_epoch": manual_retry_epoch,
            "perceptual_duplicate_retries": perceptual_duplicate_retries,
            "safe_prompt_used": safe_prompt_used,
            "reference_id": reference_id,
            "reference_hash": reference_hash,
            "flow_receipt": None,
            "flow_submission_intent": None,
            "terminal": False,
            "image_validation_v1": _image_validation_metadata(target_validation),
            **flow_frame_metadata,
        },
    )
    _log_scene_generation(
        video_id=video_id,
        scene_index=int(scene.get("index", 0)),
        media_type="image",
        state="completed",
        attempt=generation_attempt,
        started_at=started_at,
    )
    return target_validation if return_validation else target


def _generate_scene_image(
    *,
    video_id: int,
    scene: dict,
    scene_count: int,
    profile: dict,
    settings: dict,
    reference_path: Path | None,
    reference_id: str,
    progress,
    cancel_check,
    existing_hashes: set[str] | None = None,
    existing_perceptual_hashes: list[ImagePerceptualFingerprint] | None = None,
    force_new_project: bool = False,
) -> Path:
    async def _run() -> Path:
        async with _flow_worker_session(
            video_id,
            force_new_project=force_new_project,
        ) as worker:
            return await _generate_scene_image_async(
                video_id=video_id,
                scene=scene,
                scene_count=scene_count,
                profile=profile,
                settings=settings,
                reference_path=reference_path,
                reference_id=reference_id,
                progress=progress,
                cancel_check=cancel_check,
                worker=worker,
                existing_hashes=existing_hashes,
                existing_perceptual_hashes=existing_perceptual_hashes,
                force_new_project=force_new_project,
            )

    return asyncio.run(_run())


async def _generate_scene_images_with_worker(
    *,
    video_id: int,
    scenes: list[dict],
    profile: dict | None = None,
    reference_profile: dict | None = None,
    settings: dict | None = None,
    progress,
    cancel_check,
    worker,
    force_new_project: bool = False,
) -> list[Path]:
    settings = settings or {}
    references: dict[str, Path] = {}
    image_hashes: set[str] = set()
    image_perceptual_hashes: list[ImagePerceptualFingerprint] = []
    completed_paths: list[Path] = []
    need_force_new = force_new_project
    artifact_snapshot = db.list_latest_video_artifacts(video_id, ("scene:",))
    reference_hash_cache: dict[tuple[str, int, int], str] = {}
    for scene in scenes:
        cancel_check()
        reference_id = str(scene.get("primary_reference_id") or "").strip()
        scene_ref_path = scene.get("reference_path")
        if scene_ref_path and Path(scene_ref_path).is_file():
            reference_path = Path(scene_ref_path)
        else:
            reference_path = references.get(reference_id) if reference_id else None
        validation_result = await _generate_scene_image_async(
            video_id=video_id,
            scene=scene,
            scene_count=len(scenes),
            profile=profile or {},
            settings=settings,
            reference_path=reference_path,
            reference_id=reference_id,
            progress=progress,
            cancel_check=cancel_check,
            worker=worker,
            existing_hashes=image_hashes,
            existing_perceptual_hashes=image_perceptual_hashes,
            force_new_project=need_force_new,
            artifact_snapshot=artifact_snapshot,
            reindex_candidates=list(artifact_snapshot.values()),
            reference_hash_cache=reference_hash_cache,
            return_validation=True,
        )
        need_force_new = False
        validation = (
            validation_result
            if isinstance(validation_result, ValidatedImageArtifact)
            else _validate_image_file(Path(validation_result))
        )
        image_path = validation.path
        image_hash = validation.sha256
        if image_hash in image_hashes:
            raise SceneVisualDuplicateError(
                "Tạo ảnh trùng hệt cảnh trước; dừng để tránh video lặp ảnh."
            )
        image_fingerprint = validation.fingerprint
        if _matches_existing_perceptual_fingerprint(
            image_fingerprint,
            image_perceptual_hashes,
        ):
            raise SceneVisualDuplicateError(
                "Tạo ảnh quá giống cảnh trước; dừng để tránh video lặp ảnh."
            )
        image_hashes.add(image_hash)
        image_perceptual_hashes.append(image_fingerprint)
        completed_paths.append(image_path)
        if reference_id and reference_id not in references:
            references[reference_id] = image_path
    return completed_paths


def generate_scene_images(
    *,
    video_id: int,
    scenes: list[dict],
    profile: dict | None = None,
    reference_profile: dict | None = None,
    settings: dict | None = None,
    progress,
    cancel_check,
    force_new_project: bool = False,
) -> list[Path]:
    if force_new_project:
        purge_all_scene_artifacts(video_id)

    async def _run() -> list[Path]:
        async with _flow_worker_session(
            video_id,
            force_new_project=force_new_project,
        ) as worker:
            return await _generate_scene_images_with_worker(
                video_id=video_id,
                scenes=scenes,
                profile=profile,
                reference_profile=reference_profile,
                settings=settings,
                progress=progress,
                cancel_check=cancel_check,
                worker=worker,
                force_new_project=force_new_project,
            )

    return asyncio.run(_run())


async def _generate_scene_video_async(
    *,
    video_id: int,
    scene: dict,
    scene_count: int,
    start_frame_path: Path,
    end_frame_path: Path | None = None,
    profile: dict | None = None,
    settings: dict | None = None,
    progress,
    cancel_check,
    worker,
    force_new_project: bool = False,
    submit_only: bool = False,
    existing_video_hashes: set[str] | None = None,
    video_number: int | None = None,
    video_count: int | None = None,
    artifact_snapshot: dict[str, dict] | None = None,
    start_frame_hash: str = "",
    end_frame_hash: str = "",
) -> Path:
    from nexus_engine.services.google_flow_worker import (
        FlowCreditExhausted,
        FlowFrameAttachmentError,
        FlowGenerationError,
        FlowVideoCreditExhausted,
        FlowVideoPending,
        FlowVideoWaitExpired,
    )

    settings = settings or {}
    video_neg = str(settings.get("video_negative_prompt") or "").strip()
    negative_prompt = video_neg if video_neg else str(settings.get("avoid_prompt") or settings.get("negative_prompt") or "")
    fixed_seed = int(_sha256_bytes(str(video_id).encode("utf-8"))[:15], 16)
    cancel_check()
    start_hash = start_frame_hash or (
        _sha256_file(start_frame_path)
        if start_frame_path and start_frame_path.is_file()
        else ""
    )
    end_hash = end_frame_hash or (
        _sha256_file(end_frame_path)
        if end_frame_path and end_frame_path.is_file()
        else ""
    )
    
    target_duration_seconds = _scene_video_target_duration(scene, settings)
    try:
        timeline_duration_seconds = float(scene.get("duration") or target_duration_seconds)
    except (AttributeError, TypeError, ValueError):
        timeline_duration_seconds = target_duration_seconds
    if not math.isfinite(timeline_duration_seconds) or timeline_duration_seconds <= 0:
        timeline_duration_seconds = target_duration_seconds
    content_hash = _scene_video_hash(
        video_id,
        scene,
        profile,
        settings,
        negative_prompt,
        start_hash,
        end_hash,
    )
    artifact_type = f"scene_video:{scene['index']}"
    existing = (
        artifact_snapshot.get(artifact_type)
        if artifact_snapshot is not None
        else db.get_latest_video_artifact(video_id, artifact_type)
    )
    existing_metadata = existing.get("metadata", {}) if existing else {}
    safe_existing_metadata = {
        key: value
        for key, value in existing_metadata.items()
        if key not in {"prompt", "action", "transcript"}
    }
    receipt = existing_metadata.get("flow_receipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    recoverable_reason_codes = {
        "flow_generation_timeout",
        "flow_generation_start_error",
        "flow_result_missing_error",
        "flow_agent_stalled_error",
        "flow_video_start_pending",
        "flow_video_result_pending",
        "flow_video_wait_pending",
        "flow_video_pending",
        "flow_video_output_unverified",
        "flow_video_download_pending",
        "frame_picker_ui_error",
        "known_frame_missing",
    }
    terminal_reason_codes = {
        "flow_credit_exhausted",
        "flow_video_credit_exhausted",
        "flow_generation_error",
        "flow_video_wait_expired",
    }
    try:
        max_wait_seconds = max(
            0.0,
            float(
                settings.get("intro_video_max_wait_seconds")
                or FLOW_VIDEO_RECONCILIATION_TTL_SECONDS
            ),
        )
    except (TypeError, ValueError):
        max_wait_seconds = FLOW_VIDEO_RECONCILIATION_TTL_SECONDS
    now_utc = dt.datetime.now(dt.timezone.utc)
    pending_expired = False
    is_reconciliation_checkpoint = bool(
        not force_new_project
        and existing
        and existing.get("content_hash") == content_hash
        and receipt.get("request_key")
        and (
            existing.get("status") == "queued"
            or (
                existing.get("status") == "failed"
                and str(existing_metadata.get("reason_code") or "")
                in recoverable_reason_codes
            )
        )
    )
    if is_reconciliation_checkpoint:
        queued_since = str(
            existing_metadata.get("queued_since") or existing.get("updated_at") or ""
        )
        try:
            queued_at = dt.datetime.fromisoformat(queued_since)
            if queued_at.tzinfo is None:
                queued_at = queued_at.replace(tzinfo=dt.timezone.utc)
            pending_age = max(
                0.0,
                (now_utc - queued_at).total_seconds(),
            )
        except (TypeError, ValueError):
            pending_age = 0.0
        receipt_deadline = _parse_utc_timestamp(receipt.get("deadline_at"))
        pending_expired = (
            not receipt.get("request_key")
            or (
                receipt_deadline is not None
                and receipt_deadline <= now_utc
            )
            or pending_age >= max_wait_seconds
        )

    if (
        not force_new_project
        and existing
        and existing.get("content_hash") == content_hash
        and existing.get("status") == "completed"
    ):
        artifact_path = Path(existing["path"])
        if artifact_path.exists() and artifact_path.stat().st_size > 1000:
            cached_hash = _sha256_file(artifact_path)
            if existing_video_hashes is None or cached_hash not in existing_video_hashes:
                return artifact_path
            logger.warning(
                "Cached scene video %s duplicates another intro clip; regenerating.",
                scene.get("index"),
            )
            if existing.get("id"):
                db.delete_video_artifact(existing["id"])
            artifact_path.unlink(missing_ok=True)
    elif existing and existing.get("content_hash") != content_hash:
        logger.info(
            "Ignoring stale scene video cache for video=%s scene=%s: expected=%s actual=%s",
            video_id,
            scene.get("index"),
            content_hash,
            existing.get("content_hash"),
        )

    target = SCENES_DIR / f"{video_id}_{scene['index']}_video_{content_hash[:8]}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)

    if not force_new_project and target.exists() and target.stat().st_size > 1000:
        try:
            probe_check = probe_scene_video(target)
            if probe_check and probe_check.get("duration_seconds", 0) > 0.5:
                cached_hash = _sha256_file(target)
                if existing_video_hashes is None or cached_hash not in existing_video_hashes:
                    logger.info(
                        "Reusing valid existing target video for video=%s scene=%s: %s",
                        video_id,
                        scene.get("index"),
                        target,
                    )
                    return target
        except Exception:
            pass

    terminal_reason = str(existing_metadata.get("reason_code") or "")
    if (
        not force_new_project
        and existing
        and existing.get("content_hash") == content_hash
        and existing.get("status") == "failed"
        and (
            existing_metadata.get("terminal") is True
            or terminal_reason in terminal_reason_codes
        )
    ):
        cached_error = str(existing_metadata.get("error") or "").strip()
        if terminal_reason in {"flow_credit_exhausted", "flow_video_credit_exhausted"}:
            raise FlowVideoCreditExhausted(
                cached_error or "Google Flow đã xác nhận hết hạn mức video."
            )
        if terminal_reason == "flow_video_wait_expired":
            raise FlowVideoWaitExpired(
                cached_error or "Google Flow đã hết thời hạn đối soát video."
            )
        raise FlowGenerationError(
            cached_error or "Google Flow đã từ chối yêu cầu tạo video."
        )

    previous_attempt = int(existing_metadata.get("generation_attempt") or 0)
    try:
        duration_retry_count = max(
            0,
            min(
                MAX_SCENE_VIDEO_GENERATION_ATTEMPTS - 1,
                int(existing_metadata.get("duration_retry_count") or 0),
            ),
        )
    except (TypeError, ValueError):
        duration_retry_count = 0
    generation_attempt = (
        previous_attempt if is_reconciliation_checkpoint else previous_attempt + 1
    )
    generation_attempt = max(1, generation_attempt)
    request_key = (
        str(receipt.get("request_key") or "")
        if is_reconciliation_checkpoint
        else secrets.token_hex(10)
    )
    checkpoint_metadata = {
        **safe_existing_metadata,
        "scene_index": max(0, int(scene.get("index") or 0)),
        "seed": fixed_seed,
        "generation_attempt": generation_attempt,
        "target_duration_seconds": round(target_duration_seconds, 3),
        "generation_target_seconds": round(target_duration_seconds, 3),
        "timeline_duration_seconds": round(timeline_duration_seconds, 3),
        "duration_retry_count": duration_retry_count,
        "start_hash": start_hash,
        "end_hash": end_hash,
        "start_frame": start_frame_path.name if start_frame_path else "",
        "end_frame": end_frame_path.name if end_frame_path else "",
    }
    
    started_at = time.monotonic()
    display_video_number = int(video_number or (int(scene.get("index", 0)) + 1))
    display_video_count = int(video_count or scene_count)
    progress(
        f"Đang tạo video intro {display_video_number}/{display_video_count} bằng Google Flow Veo",
        f"generating_flow_video {display_video_number}/{display_video_count}",
    )
    
    db.upsert_video_artifact(
        video_id=video_id,
        artifact_type=artifact_type,
        path=str(target),
        content_hash=content_hash,
        status="processing",
        mime_type="video/mp4",
        metadata=checkpoint_metadata,
    )

    flow_timing: dict[str, object] = {}
    clip_probe: dict[str, object] = {}
    best_candidate_path: Path | None = None
    best_candidate_probe: dict[str, object] = {}
    best_candidate_hash = ""

    def candidate_path_for_attempt(attempt: int) -> Path:
        return target.with_name(f"{target.name}.attempt-{max(1, int(attempt))}.part")

    def trusted_candidate_path(raw_path: object) -> Path | None:
        raw_value = str(raw_path or "").strip()
        if not raw_value:
            return None
        candidate = Path(raw_value)
        try:
            if candidate.parent.resolve() != target.parent.resolve():
                return None
        except OSError:
            return None
        if not (
            candidate.name.startswith(f"{target.name}.attempt-")
            and candidate.name.endswith(".part")
        ):
            return None
        return candidate

    stored_candidate = trusted_candidate_path(
        existing_metadata.get("duration_candidate_path")
    )
    if stored_candidate and stored_candidate.is_file() and stored_candidate.stat().st_size > 1000:
        try:
            stored_probe = probe_scene_video(stored_candidate)
            if float(stored_probe.get("duration_seconds") or 0.0) > 0.5:
                best_candidate_path = stored_candidate
                best_candidate_probe = stored_probe
                best_candidate_hash = _sha256_file(stored_candidate)
        except Exception as exc:
            logger.warning(
                "Ignoring invalid duration candidate for video=%s scene=%s: %s",
                video_id,
                scene.get("index"),
                security_logging.redact_sensitive(exc),
            )

    def complete_with_candidate(
        candidate_path: Path,
        candidate_probe: dict[str, object],
        *,
        resolution: str,
    ) -> Path:
        source_duration = float(candidate_probe.get("duration_seconds") or 0.0)
        shortfall = max(0.0, target_duration_seconds - source_duration)
        duration_met = shortfall <= VIDEO_HOLD_ONLY_MAX_SECONDS + 1e-6
        candidate_path.replace(target)
        for stale_candidate in target.parent.glob(f"{target.name}.attempt-*.part"):
            if stale_candidate != target:
                stale_candidate.unlink(missing_ok=True)
        completed_metadata = {
            **checkpoint_metadata,
            "generation_attempt": generation_attempt,
            "duration_retry_count": duration_retry_count,
            "duration_quality": {
                "target_seconds": round(target_duration_seconds, 3),
                "source_seconds": round(source_duration, 3),
                "shortfall_seconds": round(shortfall, 3),
                "retry_count": duration_retry_count,
                "requirement_met": duration_met,
            },
            "flow_timing": flow_timing,
        }
        for stale_error_key in (
            "error",
            "failure_stage",
            "reason_code",
            "fallback_reason_code",
            "queued_since",
            "next_retry_at",
            "reconciliation_poll_count",
            "terminal",
            "duration_candidate_path",
            "duration_candidate_seconds",
            "duration_candidate_sha256",
            "duration_retry_pending",
        ):
            completed_metadata.pop(stale_error_key, None)
        db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(target),
            content_hash=content_hash,
            status="completed",
            mime_type="video/mp4",
            size_bytes=target.stat().st_size,
            duration_seconds=source_duration,
            width=int(candidate_probe.get("width") or 0),
            height=int(candidate_probe.get("height") or 0),
            codecs={"video": str(candidate_probe.get("video_codec") or "")},
            metadata=completed_metadata,
        )
        progress(
            f"Đã tải video {display_video_number}/{display_video_count}",
            "downloading_flow_video",
        )
        _log_scene_generation(
            video_id=video_id,
            scene_index=int(scene.get("index", 0)),
            media_type="video",
            state="completed",
            attempt=generation_attempt,
            started_at=started_at,
            detail=resolution,
        )
        return target
    try:
        if not start_frame_path or not start_frame_path.is_file():
            raise FlowFrameAttachmentError(
                f"Thiếu start frame cho video scene {scene['index']}."
            )
        if not end_frame_path or not end_frame_path.is_file():
            raise FlowFrameAttachmentError(
                f"Thiếu end frame cho video scene {scene['index']}; cần đủ cặp ảnh gối đầu."
            )
        if pending_expired and _flow_mock_enabled():
            raise FlowVideoPending(
                f"Video scene {scene.get('index')} đã quá thời hạn đối soát.",
                reason_code="flow_video_wait_pending",
                receipt=receipt,
            )

        remaining_attempt_slots = max(
            1,
            MAX_SCENE_VIDEO_GENERATION_ATTEMPTS - duration_retry_count,
        )
        for _duration_attempt_slot in range(remaining_attempt_slots):
            cancel_check()
            attempt_candidate = candidate_path_for_attempt(generation_attempt)
            attempt_candidate.unlink(missing_ok=True)
            _log_scene_generation(
                video_id=video_id,
                scene_index=int(scene.get("index", 0)),
                media_type="video",
                state="submitted",
                attempt=generation_attempt,
                started_at=started_at,
                detail=("duration_retry" if duration_retry_count else "initial"),
            )
            if _flow_mock_enabled():
                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                subprocess.run(
                    [
                        ffmpeg_exe, "-hide_banner", "-y",
                        "-loop", "1", "-i", str(start_frame_path),
                        "-t", f"{target_duration_seconds:.3f}",
                        "-vf", f"scale={TARGET_WIDTH}:{TARGET_HEIGHT},fps={TARGET_FPS}",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-f", "mp4", str(attempt_candidate),
                    ],
                    capture_output=True,
                    check=True,
                )
            else:
                if worker is None:
                    raise VideoProductionError("Google Flow worker chưa được khởi tạo.")
                video_rec = db.get_video(video_id) or {}
                video_title = str(
                    video_rec.get("title") or video_rec.get("generated_title") or ""
                )
                scene_action = str(
                    scene.get("action") or scene.get("transcript") or ""
                )
                style_str = str(
                    settings.get("style_prompt")
                    or (profile or {}).get("style_prompt")
                    or ""
                )
                video_prompt = _format_scene_video_prompt(
                    scene.get("prompt", ""),
                    scene_action=scene_action,
                    style_prompt=style_str,
                    video_style_prompt=str(settings.get("video_style_prompt") or ""),
                    video_prompt_template=str(settings.get("video_prompt_template") or ""),
                    video_motion_prompt=str(settings.get("video_motion_prompt") or ""),
                    video_title=video_title,
                    duration_seconds=target_duration_seconds,
                    has_start_frame=True,
                    has_end_frame=True,
                )
                if duration_retry_count and best_candidate_probe:
                    previous_duration = float(
                        best_candidate_probe.get("duration_seconds") or 0.0
                    )
                    previous_duration_label = (
                        f"{previous_duration:.3f}".rstrip("0").rstrip(".")
                    )
                    target_duration_label = (
                        f"{target_duration_seconds:.3f}".rstrip("0").rstrip(".")
                    )
                    video_prompt = (
                        f"{video_prompt} The previous result was only "
                        f"{previous_duration_label} seconds; this retry must cover the full "
                        f"{target_duration_label}-second target with continuous motion."
                    )
                ref_ids = []
                if scene.get("primary_reference_id"):
                    ref_ids.append(str(scene["primary_reference_id"]))

                existing_flow_timing = existing_metadata.get("flow_timing")
                if not isinstance(existing_flow_timing, dict):
                    existing_flow_timing = {}
                baseline_error_count = existing_flow_timing.get(
                    "video_error_count_before_submit"
                )
                baseline_tile_count = existing_flow_timing.get(
                    "video_tile_count_before_submit"
                )
                try:
                    baseline_error_count = (
                        max(0, int(baseline_error_count))
                        if baseline_error_count is not None
                        else None
                    )
                except (TypeError, ValueError):
                    baseline_error_count = None
                try:
                    baseline_tile_count = (
                        max(0, int(baseline_tile_count))
                        if baseline_tile_count is not None
                        else None
                    )
                except (TypeError, ValueError):
                    baseline_tile_count = None
                video_url = await worker.generate_scene_video(
                    prompt=video_prompt,
                    avoid_prompt=negative_prompt,
                    start_frame_path=start_frame_path,
                    end_frame_path=end_frame_path,
                    reference_ids=ref_ids,
                    video_settings={
                        "video_model": str(
                            settings.get("video_model") or "omni_1_1_flash"
                        ),
                        "video_aspect_ratio": str(
                            settings.get("video_aspect_ratio") or "16:9"
                        ),
                        "video_output_count": int(
                            settings.get("video_output_count") or 1
                        ),
                    },
                    scene_index=int(scene.get("index", 0)),
                    reconcile_only=is_reconciliation_checkpoint,
                    video_error_count_before_submit=baseline_error_count,
                    video_tile_count_before_submit=baseline_tile_count,
                    request_key=request_key,
                    submit_only=submit_only,
                    request_attempt=generation_attempt,
                    deadline_seconds=max_wait_seconds,
                )
                await worker.download_video(video_url, str(attempt_candidate))
                timing_snapshot = worker.get_last_video_timing()
                flow_timing = {
                    **existing_flow_timing,
                    **(timing_snapshot if isinstance(timing_snapshot, dict) else {}),
                }

            if not attempt_candidate.is_file() or attempt_candidate.stat().st_size < 1000:
                raise RuntimeError(
                    f"Video tạo từ Google Flow Veo không hợp lệ hoặc quá nhỏ: {attempt_candidate}"
                )
            clip_probe = probe_scene_video(attempt_candidate)
            clip_hash = _sha256_file(attempt_candidate)
            if existing_video_hashes is not None and clip_hash in existing_video_hashes:
                raise SceneVideoDuplicateError(
                    f"Clip scene {scene.get('index')} trùng SHA-256 với clip intro đã nhận trước đó."
                )

            candidate_duration = float(clip_probe.get("duration_seconds") or 0.0)
            best_duration = float(
                best_candidate_probe.get("duration_seconds") or 0.0
            )
            if best_candidate_path is None or candidate_duration > best_duration:
                if best_candidate_path and best_candidate_path != attempt_candidate:
                    best_candidate_path.unlink(missing_ok=True)
                best_candidate_path = attempt_candidate
                best_candidate_probe = clip_probe
                best_candidate_hash = clip_hash
            else:
                attempt_candidate.unlink(missing_ok=True)

            best_duration = float(
                best_candidate_probe.get("duration_seconds") or 0.0
            )
            shortfall = max(0.0, target_duration_seconds - best_duration)
            should_retry_duration = (
                shortfall > VIDEO_HOLD_ONLY_MAX_SECONDS + 1e-6
                and duration_retry_count
                < MAX_SCENE_VIDEO_GENERATION_ATTEMPTS - 1
            )
            if not should_retry_duration:
                resolution = (
                    "retry_succeeded"
                    if duration_retry_count
                    and shortfall <= VIDEO_HOLD_ONLY_MAX_SECONDS
                    else "retry_best_effort"
                    if duration_retry_count
                    else "accepted"
                )
                return complete_with_candidate(
                    best_candidate_path,
                    best_candidate_probe,
                    resolution=resolution,
                )

            duration_retry_count += 1
            generation_attempt += 1
            request_key = secrets.token_hex(10)
            receipt = {}
            is_reconciliation_checkpoint = False
            pending_expired = False
            checkpoint_metadata = {
                **checkpoint_metadata,
                "generation_attempt": generation_attempt,
                "duration_retry_count": duration_retry_count,
                "duration_retry_pending": True,
                "duration_candidate_path": str(best_candidate_path),
                "duration_candidate_seconds": round(best_duration, 3),
                "duration_candidate_sha256": best_candidate_hash,
            }
            for retry_stale_key in (
                "flow_receipt",
                "queued_since",
                "next_retry_at",
                "reconciliation_poll_count",
                "error",
                "failure_stage",
                "reason_code",
                "fallback_reason_code",
                "terminal",
            ):
                checkpoint_metadata.pop(retry_stale_key, None)
            existing_metadata = checkpoint_metadata
            progress(
                f"Video intro {display_video_number}/{display_video_count} chỉ dài "
                f"{best_duration:.1f}/{target_duration_seconds:.1f} giây; đang thử lại một lần",
                f"retrying_flow_video_duration {display_video_number}/{display_video_count}",
            )
            db.upsert_video_artifact(
                video_id=video_id,
                artifact_type=artifact_type,
                path=str(target),
                content_hash=content_hash,
                status="processing",
                mime_type="video/mp4",
                metadata=checkpoint_metadata,
            )

        if best_candidate_path and best_candidate_probe:
            return complete_with_candidate(
                best_candidate_path,
                best_candidate_probe,
                resolution="retry_best_effort",
            )
        raise VideoProductionError("Không nhận được ứng viên video intro hợp lệ.")
    except FlowVideoPending as exc:
        if worker is not None and hasattr(worker, "get_last_video_timing"):
            timing_snapshot = worker.get_last_video_timing()
            previous_timing = existing_metadata.get("flow_timing")
            flow_timing = {
                **(previous_timing if isinstance(previous_timing, dict) else {}),
                **(timing_snapshot if isinstance(timing_snapshot, dict) else {}),
            }
        if pending_expired:
            if (
                duration_retry_count
                and best_candidate_path
                and best_candidate_path.is_file()
                and best_candidate_probe
            ):
                cancel_check()
                logger.warning(
                    "Duration retry expired for video=%s scene=%s; keeping best %.3fs candidate for %.3fs target.",
                    video_id,
                    scene.get("index"),
                    float(best_candidate_probe.get("duration_seconds") or 0.0),
                    target_duration_seconds,
                )
                return complete_with_candidate(
                    best_candidate_path,
                    best_candidate_probe,
                    resolution="retry_wait_expired_best_effort",
                )
            logger.info(
                "Scene %s video wait expired after %.0f seconds; falling back to base image.",
                scene.get("index"),
                max_wait_seconds,
            )
            wait_error = FlowVideoWaitExpired(
                f"Google Flow không cung cấp video tải xuống cho scene {scene.get('index')} "
                f"trước khi hết thời hạn đối soát {max_wait_seconds:.0f} giây."
            )
            db.upsert_video_artifact(
                video_id=video_id,
                artifact_type=artifact_type,
                path=str(target),
                content_hash=content_hash,
                status="failed",
                mime_type="video/mp4",
                metadata={
                    **checkpoint_metadata,
                    "error": security_logging.redact_sensitive(wait_error),
                    "failure_stage": "reconciliation",
                    "reason_code": "flow_video_wait_expired",
                    "fallback_reason_code": "flow_video_wait_expired",
                    "terminal": True,
                    "flow_timing": flow_timing,
                },
            )
            raise wait_error
        incoming_receipt = dict(exc.receipt or {})
        if is_reconciliation_checkpoint and receipt:
            pending_receipt = dict(receipt)
            for key, value in incoming_receipt.items():
                current_value = pending_receipt.get(key)
                if key not in pending_receipt or current_value is None or current_value == "":
                    pending_receipt[key] = value
        else:
            pending_receipt = incoming_receipt
        if (
            not pending_receipt
            and worker is not None
            and hasattr(worker, "get_last_generation_receipt")
        ):
            worker_receipt = worker.get_last_generation_receipt()
            if isinstance(worker_receipt, dict):
                pending_receipt = dict(worker_receipt)
        if is_reconciliation_checkpoint and receipt:
            for key, value in receipt.items():
                if value is not None and value != "":
                    pending_receipt[key] = value
        if not pending_receipt:
            pending_receipt = _fallback_flow_receipt(
                request_key=request_key,
                media_type="video",
                scene_index=int(scene.get("index", 0)),
                project_id="",
                prompt_hash=content_hash,
                frame_hashes=[start_hash, end_hash],
                attempt=generation_attempt,
                deadline_seconds=max_wait_seconds,
            )
        safe_error = security_logging.redact_sensitive(exc)
        if is_reconciliation_checkpoint:
            queued_since = str(
                existing_metadata.get("queued_since")
                or receipt.get("submitted_at")
                or pending_receipt.get("submitted_at")
                or db.utc_now()
            )
        else:
            queued_since = str(
                pending_receipt.get("submitted_at")
                or existing_metadata.get("queued_since")
                or db.utc_now()
            )
        previous_poll_count = int(
            existing_metadata.get("reconciliation_poll_count") or 0
        )
        reconciliation_poll_count = previous_poll_count + (
            1 if is_reconciliation_checkpoint else 0
        )
        next_retry_at = (
            dt.datetime.now(dt.timezone.utc)
            + dt.timedelta(seconds=FLOW_MEDIA_RECONCILIATION_POLL_SECONDS)
        ).isoformat()
        exc.queued_since = queued_since
        exc.next_retry_at = next_retry_at
        exc.reconciliation_poll_count = reconciliation_poll_count
        exc.retry_delay_seconds = FLOW_MEDIA_RECONCILIATION_POLL_SECONDS
        exc.pending_video_scene_indices = [int(scene.get("index", 0))]
        db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(target),
            content_hash=content_hash,
            status="queued",
            mime_type="video/mp4",
            metadata={
                **checkpoint_metadata,
                "flow_receipt": pending_receipt or receipt,
                "queued_since": queued_since,
                "error": safe_error,
                "failure_stage": "reconciliation",
                "reason_code": _safe_reason_code(exc),
                "next_retry_at": next_retry_at,
                "reconciliation_poll_count": reconciliation_poll_count,
                "terminal": False,
                "flow_timing": flow_timing,
            },
        )
        progress(
            f"Google Flow vẫn đang xử lý video intro {display_video_number}/{display_video_count}; sẽ tự đối soát lại",
            "waiting_flow_video",
        )
        _log_scene_generation(
            video_id=video_id,
            scene_index=int(scene.get("index", 0)),
            media_type="video",
            state="reconciliation_pending",
            attempt=generation_attempt,
            started_at=started_at,
            detail=_safe_reason_code(exc),
        )
        raise
    except Exception as exc:
        if worker is not None and hasattr(worker, "get_last_video_timing"):
            timing_snapshot = worker.get_last_video_timing()
            flow_timing = timing_snapshot if isinstance(timing_snapshot, dict) else {}
        if (
            duration_retry_count
            and best_candidate_path
            and best_candidate_path.is_file()
            and best_candidate_probe
        ):
            cancel_check()
            logger.warning(
                "Duration retry failed for video=%s scene=%s; keeping best %.3fs candidate for %.3fs target: %s",
                video_id,
                scene.get("index"),
                float(best_candidate_probe.get("duration_seconds") or 0.0),
                target_duration_seconds,
                security_logging.redact_sensitive(exc),
            )
            return complete_with_candidate(
                best_candidate_path,
                best_candidate_probe,
                resolution="retry_failed_best_effort",
            )
        failure_details = _video_failure_details(exc)
        failure_stage = failure_details["failure_stage"]
        reason_code = failure_details["reason_code"]
        safe_error = security_logging.redact_sensitive(exc)
        try:
            target.unlink(missing_ok=True)
            for stale_candidate in target.parent.glob(
                f"{target.name}.attempt-*.part"
            ):
                stale_candidate.unlink(missing_ok=True)
        except Exception:
            pass
        db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(target),
            content_hash=content_hash,
            status="failed",
            mime_type="video/mp4",
            metadata={
                **checkpoint_metadata,
                "error": safe_error,
                "failure_stage": failure_stage,
                "reason_code": reason_code,
                "fallback_reason_code": reason_code,
                "terminal": True,
                "flow_timing": flow_timing,
            },
        )
        _log_scene_generation(
            video_id=video_id,
            scene_index=int(scene.get("index", 0)),
            media_type="video",
            state="video_checkpoint_failed",
            attempt=generation_attempt,
            started_at=started_at,
            detail=f"{failure_stage}:{reason_code}",
        )
        raise


def _generate_scene_video(
    *,
    video_id: int,
    scene: dict,
    scene_count: int,
    start_frame_path: Path,
    end_frame_path: Path | None = None,
    profile: dict | None = None,
    settings: dict | None = None,
    progress,
    cancel_check,
    force_new_project: bool = False,
) -> Path:
    async def _run() -> Path:
        async with _flow_worker_session(
            video_id,
            force_new_project=force_new_project,
        ) as worker:
            return await _generate_scene_video_async(
                video_id=video_id,
                scene=scene,
                scene_count=scene_count,
                start_frame_path=start_frame_path,
                end_frame_path=end_frame_path,
                profile=profile,
                settings=settings,
                progress=progress,
                cancel_check=cancel_check,
                worker=worker,
                force_new_project=force_new_project,
            )

    return asyncio.run(_run())


def generate_scene_media(
    *,
    video_id: int,
    scenes: list[dict],
    profile: dict | None = None,
    reference_profile: dict | None = None,
    settings: dict | None = None,
    progress,
    cancel_check,
    force_new_project: bool = False,
    force_new_flow_project: bool = False,
) -> dict:
    """Advance one bounded Flow scheduling pass and return once all media is ready."""
    settings = settings or {}
    fallback_static = bool(settings.get("fallback_static", False))
    enable_intro_video = bool(settings.get("enable_intro_video", True)) and not fallback_static
    try:
        existing_final = db.get_latest_video_artifact(video_id, "final_mp4", status="ready")
    except Exception:
        existing_final = None
    if existing_final and Path(existing_final.get("path") or "").is_file():
        logger.info("Video %s đã có final_mp4 hoàn tất; bỏ qua generate_scene_media.", video_id)
        return {
            "media_paths": [],
            "fallback_image_paths": [],
            "intro_video_summary": _empty_intro_video_summary(enabled=enable_intro_video),
        }

    if force_new_project:
        purge_all_scene_artifacts(video_id)

    async def _run_batch() -> dict:
        from nexus_engine.services.google_flow_worker import (
            FlowAgentLimitReached,
            FlowCreditExhausted,
            FlowGenerationError,
            FlowGenerationTimeout,
            FlowImageCreditExhausted,
            FlowImageNeedsAttention,
            FlowImagePending,
            FlowMediaPending,
            FlowVideoPending,
        )
        from nexus_engine.services.chatgpt_projects import (
            FLOW_IMAGE_FALLBACK_CHAIN,
        )

        def bounded_setting(name: str, default: int, minimum: int, maximum: int) -> int:
            try:
                value = int(settings.get(name, default))
            except (TypeError, ValueError):
                value = default
            return max(minimum, min(maximum, value))

        image_limit = bounded_setting("flow_image_max_in_flight", 2, 1, 4)
        video_limit = bounded_setting("intro_video_max_in_flight", 4, 1, 12)

        exhausted_image_models: set[str] = set()
        active_image_model = str(settings.get("model") or "nano_banana_2_1")
        agent_limit_retried = False

        active_video_model = str(settings.get("video_model") or "omni_1_1_flash")

        async def _submit_scene_image_with_model_fallback(
            scene_dict: dict,
            ref_path: Path | None,
            ref_id: str,
        ):
            nonlocal active_image_model, agent_limit_retried
            while True:
                cancel_check()
                settings["model"] = active_image_model
                try:
                    return await _generate_scene_image_async(
                        video_id=video_id,
                        scene=scene_dict,
                        scene_count=len(scenes),
                        profile=profile or {},
                        settings=settings,
                        reference_path=ref_path,
                        reference_id=ref_id,
                        progress=progress,
                        cancel_check=cancel_check,
                        worker=worker,
                        existing_hashes=image_hashes,
                        existing_perceptual_hashes=image_perceptual_hashes,
                        force_new_project=force_new_project,
                        force_new_flow_project=force_new_flow_project,
                        submit_only=True,
                        artifact_snapshot=artifact_snapshot,
                        reindex_candidates=reindex_candidates,
                        reference_hash_cache=reference_hash_cache,
                        validation_counters=validation_counters,
                        return_validation=True,
                    )
                except FlowImageCreditExhausted as exc:
                    exhausted_image_models.add(active_image_model)
                    available_models = [m for m in FLOW_IMAGE_FALLBACK_CHAIN if m not in exhausted_image_models]
                    if not available_models:
                        logger.warning(
                            "Tất cả model tạo ảnh trong fallback chain đã hết quota: %s",
                            exhausted_image_models,
                        )
                        raise
                    next_model = available_models[0]
                    prev_model = active_image_model
                    active_image_model = next_model
                    settings["model"] = next_model
                    logger.warning(
                        "flow_image model %s exhausted; rotating to %s",
                        prev_model,
                        next_model,
                    )
                    progress(
                        f"Google Flow: Model ảnh {prev_model} đã hết hạn mức; tự động chuyển sang {next_model}...",
                        f"flow_image_model_rotation {int(scene_dict.get('index', 0)) + 1}/{len(scenes)}",
                    )
                    await worker.ensure_agent_image_settings(
                        {
                            "model": next_model,
                            "aspect_ratio": str(settings.get("aspect_ratio") or "16:9"),
                            "output_count": int(settings.get("output_count") or 1),
                        },
                        force=True,
                    )
                    continue
                except FlowAgentLimitReached as exc:
                    exhausted_image_models.add(active_image_model)
                    available_models = [m for m in FLOW_IMAGE_FALLBACK_CHAIN if m not in exhausted_image_models]
                    if not available_models or agent_limit_retried:
                        logger.warning(
                            "Flow Agent interaction limit reached; stopping cleanly at checkpoint: %s",
                            exc,
                        )
                        raise
                    agent_limit_retried = True
                    next_model = available_models[0]
                    prev_model = active_image_model
                    active_image_model = next_model
                    settings["model"] = next_model
                    logger.warning(
                        "flow_image agent limit reached; trying model switch to %s once",
                        next_model,
                    )
                    progress(
                        f"Google Flow: Chạm giới hạn tác nhân; thử chuyển sang {next_model}...",
                        "flow_agent_limit_retry",
                    )
                    await worker.ensure_agent_image_settings(
                        {
                            "model": next_model,
                            "aspect_ratio": str(settings.get("aspect_ratio") or "16:9"),
                            "output_count": int(settings.get("output_count") or 1),
                        },
                        force=True,
                    )
                    continue

        snapshot_started = time.monotonic()
        artifact_snapshot = db.list_latest_video_artifacts(
            video_id,
            ("scene:", "scene_video:"),
        )
        reindex_candidates = [
            artifact
            for artifact_type, artifact in artifact_snapshot.items()
            if artifact_type.startswith("scene:")
        ]
        logger.info(
            "flow_preflight video_id=%s state=snapshot_loaded artifacts=%s elapsed=%.3f",
            video_id,
            len(artifact_snapshot),
            max(0.0, time.monotonic() - snapshot_started),
        )
        requested_positions = [
            index
            for index, scene in enumerate(scenes)
            if enable_intro_video
            and bool(scene.get("is_video") or scene.get("media_type") == "video")
        ]
        video_ordinal = {
            position: ordinal
            for ordinal, position in enumerate(requested_positions, start=1)
        }

        def remote_counts() -> tuple[int, int]:
            def waiting(artifact: dict | None) -> bool:
                if not artifact:
                    return False
                status = str(artifact.get("status") or "")
                if status not in {"queued", "processing", "retry_wait"}:
                    return False
                metadata = artifact.get("metadata")
                if not isinstance(metadata, dict):
                    return False
                if metadata.get("terminal") is True:
                    return False
                receipt = metadata.get("flow_receipt")
                intent = metadata.get("flow_submission_intent")
                if not receipt and not intent:
                    return False
                if isinstance(receipt, dict) and receipt.get("deadline_at"):
                    if _seconds_until(receipt.get("deadline_at")) <= 0:
                        return False
                return True

            image_pending = sum(
                waiting(artifact)
                for artifact_type, artifact in artifact_snapshot.items()
                if artifact_type.startswith("scene:")
            )
            video_pending = sum(
                waiting(artifact)
                for artifact_type, artifact in artifact_snapshot.items()
                if artifact_type.startswith("scene_video:")
            )
            return int(image_pending), int(video_pending)

        def refresh_artifact(artifact_type: str) -> dict | None:
            artifact = db.get_latest_video_artifact(video_id, artifact_type)
            if artifact is None:
                artifact_snapshot.pop(artifact_type, None)
            else:
                artifact_snapshot[artifact_type] = artifact
            return artifact

        def append_pending(target: list[dict[str, object]], exc, scene_index: int) -> None:
            target.append(
                {
                    "scene_index": scene_index,
                    "queued_since": str(getattr(exc, "queued_since", "") or ""),
                    "next_retry_at": str(getattr(exc, "next_retry_at", "") or ""),
                    "reconciliation_poll_count": int(
                        getattr(exc, "reconciliation_poll_count", 0) or 0
                    ),
                    "retry_delay_seconds": max(
                        1.0,
                        float(
                            getattr(
                                exc,
                                "retry_delay_seconds",
                                FLOW_MEDIA_RECONCILIATION_POLL_SECONDS,
                            )
                            or FLOW_MEDIA_RECONCILIATION_POLL_SECONDS
                        ),
                    ),
                }
            )

        def emit_progress(
            image_paths: list[Path | None],
            video_paths: dict[int, Path],
            image_pending: list[dict[str, object]],
            video_pending: list[dict[str, object]],
            fallback_count: int,
            *,
            phase: str,
        ) -> None:
            image_in_flight, video_in_flight = remote_counts()
            payload = {
                "phase": phase,
                "images_total": len(scenes),
                "images_completed": sum(path is not None for path in image_paths),
                "images_pending": len({int(item["scene_index"]) for item in image_pending}),
                "images_in_flight": image_in_flight,
                "videos_total": len(requested_positions),
                "videos_completed": len(video_paths),
                "videos_pending": len({int(item["scene_index"]) for item in video_pending}),
                "videos_in_flight": video_in_flight,
                "videos_fallback": fallback_count,
            }
            if phase == "images":
                message = (
                    f"Flow phase ảnh: {payload['images_completed']}/{payload['images_total']}; "
                    f"đang chờ {payload['images_pending']} ảnh"
                )
            else:
                message = (
                    f"Flow phase video intro: {payload['videos_completed']}/{payload['videos_total']}; "
                    f"đang chờ {payload['videos_pending']} video"
                )
            try:
                progress(message, "flow_media_generation", media_progress=payload)
            except TypeError:
                progress(message, "flow_media_generation")

        session_kwargs = {"force_new_project": force_new_project}
        if force_new_flow_project:
            session_kwargs["force_new_flow_project"] = True
        async with _flow_worker_session(video_id, **session_kwargs) as worker:
            base_image_paths: list[Path | None] = [None] * len(scenes)
            video_paths: dict[int, Path] = {}
            pending_images: list[dict[str, object]] = []
            pending_videos: list[dict[str, object]] = []
            references: dict[str, Path] = {}
            first_reference_position: dict[str, int] = {}
            image_hashes: set[str] = set()
            image_perceptual_hashes: list[ImagePerceptualFingerprint] = []
            validated_images: list[ValidatedImageArtifact | None] = [None] * len(scenes)
            reference_hash_cache: dict[tuple[str, int, int], str] = {}
            validation_counters: dict[str, int] = {
                "cache_hits": 0,
                "cache_misses": 0,
                "files_hashed": 0,
                "files_decoded": 0,
            }
            video_hashes: set[str] = set()
            summary = _empty_intro_video_summary(enabled=enable_intro_video)
            summary["requested_count"] = len(requested_positions)
            duration_retry_by_scene: dict[int, int] = {}

            def record_duration_quality(
                scene_index: int,
                artifact: dict | None,
            ) -> None:
                if not isinstance(artifact, dict):
                    return
                metadata = artifact.get("metadata")
                if not isinstance(metadata, dict):
                    return
                quality = metadata.get("duration_quality")
                if not isinstance(quality, dict):
                    return
                try:
                    target_seconds = float(quality.get("target_seconds"))
                    source_seconds = float(quality.get("source_seconds"))
                    retry_count = max(0, int(quality.get("retry_count") or 0))
                except (TypeError, ValueError):
                    return
                if not (
                    math.isfinite(target_seconds)
                    and target_seconds > 0
                    and math.isfinite(source_seconds)
                    and source_seconds > 0
                ):
                    return
                existing_items = summary["short_clip_scenes"]
                existing_item = next(
                    (
                        item
                        for item in existing_items
                        if int(item.get("scene_index", -1)) == int(scene_index)
                    ),
                    None,
                )
                if existing_item is not None:
                    existing_items.remove(existing_item)
                normalized_scene_index = max(0, int(scene_index))
                previous_retry_count = duration_retry_by_scene.get(
                    normalized_scene_index,
                    0,
                )
                summary["duration_retry_count"] += (
                    retry_count - previous_retry_count
                )
                duration_retry_by_scene[normalized_scene_index] = retry_count
                shortfall = max(0.0, target_seconds - source_seconds)
                if shortfall > VIDEO_HOLD_ONLY_MAX_SECONDS + 1e-6:
                    existing_items.append(
                        {
                            "scene_index": normalized_scene_index,
                            "target_seconds": round(target_seconds, 3),
                            "source_seconds": round(source_seconds, 3),
                            "retry_count": retry_count,
                        }
                    )
                summary["short_clip_count"] = len(existing_items)

            for position, scene in enumerate(scenes):
                reference_id = str(scene.get("primary_reference_id") or "").strip()
                if reference_id and reference_id not in first_reference_position:
                    first_reference_position[reference_id] = position

            preflight_started = time.monotonic()
            for position, scene in enumerate(scenes):
                cancel_check()
                scene_index = int(scene.get("index", position))
                reference_id = str(scene.get("primary_reference_id") or "").strip()
                explicit_reference = scene.get("reference_path")
                reference_path = (
                    Path(explicit_reference)
                    if explicit_reference and Path(explicit_reference).is_file()
                    else references.get(reference_id)
                )
                if (
                    reference_id
                    and reference_path is None
                    and first_reference_position.get(reference_id) != position
                ):
                    continue
                reference_hash = _cached_reference_hash(
                    reference_path,
                    reference_hash_cache,
                )
                artifact_type = f"scene:{scene_index}"
                current_artifact = artifact_snapshot.get(artifact_type)
                reusable = (
                    _resolve_reusable_scene_image_artifact(
                        video_id=video_id,
                        scene=scene,
                        profile=profile or {},
                        negative_prompt=str(
                            settings.get("avoid_prompt")
                            or settings.get("negative_prompt")
                            or ""
                        ),
                        reference_hash=reference_hash,
                        preferred_artifact=current_artifact,
                        reindex_candidates=reindex_candidates,
                        counters=validation_counters,
                    )
                    if not force_new_project
                    else None
                )
                if reusable is not None:
                    current_artifact, validation = reusable
                    artifact_snapshot[artifact_type] = current_artifact
                else:
                    validation = None
                if validation is None:
                    continue
                if validation.sha256 in image_hashes or _matches_existing_perceptual_fingerprint(
                    validation.fingerprint,
                    image_perceptual_hashes,
                ):
                    logger.warning(
                        "Cached scene image duplicates an earlier scene; scheduling regeneration "
                        "video_id=%s scene=%s",
                        video_id,
                        scene_index,
                    )
                    continue
                validated_images[position] = validation
                base_image_paths[position] = validation.path
                image_hashes.add(validation.sha256)
                image_perceptual_hashes.append(validation.fingerprint)
                if reference_id and reference_id not in references:
                    references[reference_id] = validation.path

            logger.info(
                "flow_preflight video_id=%s state=image_validation cache_hits=%s "
                "cache_misses=%s files_hashed=%s files_decoded=%s elapsed=%.3f",
                video_id,
                validation_counters["cache_hits"],
                validation_counters["cache_misses"],
                validation_counters["files_hashed"],
                validation_counters["files_decoded"],
                max(0.0, time.monotonic() - preflight_started),
            )
            logger.info(
                "flow_preflight video_id=%s state=complete elapsed=%.3f",
                video_id,
                max(0.0, time.monotonic() - snapshot_started),
            )

            # Phase 1A: Universal Reconciliation for all pending/in-flight scene checkpoints
            # Collect any scenes that were already submitted and may have completed on Flow,
            # regardless of scene index order, and without letting a failure on one scene block others.
            batch_rate_limit_delay: float | None = None
            batch_rate_limit_next_retry_at = ""
            for position, scene in enumerate(scenes):
                if validated_images[position] is not None:
                    continue
                cancel_check()
                scene_index = int(scene.get("index", position))
                artifact_type = f"scene:{scene_index}"
                current_artifact = artifact_snapshot.get(artifact_type)
                if not current_artifact:
                    continue
                current_status = str(current_artifact.get("status") or "")
                current_meta = (
                    current_artifact.get("metadata")
                    if isinstance(current_artifact.get("metadata"), dict)
                    else {}
                )
                if (
                    current_status == "retry_wait"
                    and str(current_meta.get("last_reason_code") or current_meta.get("reason_code") or "") == "flow_rate_limit"
                ):
                    wait_rem = _seconds_until(current_meta.get("next_retry_at"))
                    if wait_rem > 0:
                        batch_rate_limit_delay = (
                            wait_rem
                            if batch_rate_limit_delay is None
                            else max(batch_rate_limit_delay, wait_rem)
                        )
                        if not batch_rate_limit_next_retry_at:
                            batch_rate_limit_next_retry_at = str(current_meta.get("next_retry_at") or "")
                has_pending_token = bool(
                    current_meta.get("flow_receipt")
                    or current_meta.get("flow_submission_intent")
                )
                if current_status not in {"queued", "processing", "retry_wait"} and not has_pending_token:
                    continue

                reference_id = str(scene.get("primary_reference_id") or "").strip()
                explicit_reference = scene.get("reference_path")
                reference_path = (
                    Path(explicit_reference)
                    if explicit_reference and Path(explicit_reference).is_file()
                    else references.get(reference_id)
                )

                try:
                    validation_result = await _submit_scene_image_with_model_fallback(
                        scene,
                        reference_path,
                        reference_id,
                    )
                    validation = (
                        validation_result
                        if isinstance(validation_result, ValidatedImageArtifact)
                        else _validate_image_file(Path(validation_result))
                    )
                    refresh_artifact(artifact_type)
                    image_hashes.add(validation.sha256)
                    image_perceptual_hashes.append(validation.fingerprint)
                    validated_images[position] = validation
                    base_image_paths[position] = validation.path
                    if reference_id and reference_id not in references:
                        references[reference_id] = validation.path
                    logger.info(
                        "flow_reconcile media=image scene=%s state=collected path=%s",
                        scene_index,
                        validation.path,
                    )
                except FlowImagePending as exc:
                    if getattr(exc, "reason_code", "") == "flow_image_rate_limit_wait":
                        delay_val = float(getattr(exc, "retry_delay_seconds", 60.0) or 60.0)
                        batch_rate_limit_delay = (
                            delay_val
                            if batch_rate_limit_delay is None
                            else max(batch_rate_limit_delay, delay_val)
                        )
                        if getattr(exc, "next_retry_at", ""):
                            batch_rate_limit_next_retry_at = str(exc.next_retry_at)
                    receipt = (current_meta or {}).get("flow_receipt")
                    deadline_passed = bool(
                        isinstance(receipt, dict)
                        and receipt.get("deadline_at")
                        and _seconds_until(receipt.get("deadline_at")) <= 0
                    )
                    submitted_at_val = (
                        receipt.get("submitted_at")
                        if isinstance(receipt, dict)
                        else None
                    ) or (
                        current_meta.get("flow_submission_intent", {}).get("started_at")
                        if isinstance(current_meta.get("flow_submission_intent"), dict)
                        else None
                    )
                    elapsed_since_submit = (
                        _seconds_since(submitted_at_val)
                        if submitted_at_val
                        else 999.0
                    )
                    is_prompt_missing = getattr(exc, "reason_code", "") == "flow_image_prompt_missing"
                    if is_prompt_missing and (deadline_passed or elapsed_since_submit >= 60.0):
                        logger.info(
                            "flow_reconcile media=image scene=%s state=prompt_missing_and_reconcile_expired elapsed=%.1fs; clearing stale receipt to re-dispatch in Phase 1B",
                            scene_index,
                            elapsed_since_submit,
                        )
                        target_path = str((current_artifact or {}).get("path") or "")
                        content_hash_val = str((current_artifact or {}).get("content_hash") or "")
                        db.upsert_video_artifact(
                            video_id=video_id,
                            artifact_type=artifact_type,
                            path=target_path,
                            content_hash=content_hash_val,
                            status="queued",
                            mime_type="image/png",
                            metadata={
                                **current_meta,
                                "flow_receipt": None,
                                "flow_submission_intent": None,
                                "reason_code": "flow_prompt_missing",
                            },
                        )
                        refresh_artifact(artifact_type)
                    else:
                        refresh_artifact(artifact_type)
                        append_pending(pending_images, exc, scene_index)
                except FlowGenerationTimeout as exc:
                    logger.info(
                        "flow_reconcile media=image scene=%s state=reconcile_expired detail=%s; will re-dispatch in Phase 1B",
                        scene_index,
                        exc,
                    )
                    target_path = str((current_artifact or {}).get("path") or "")
                    content_hash_val = str((current_artifact or {}).get("content_hash") or "")
                    db.upsert_video_artifact(
                        video_id=video_id,
                        artifact_type=artifact_type,
                        path=target_path,
                        content_hash=content_hash_val,
                        status="queued",
                        mime_type="image/png",
                        metadata={
                            **current_meta,
                            "flow_receipt": None,
                            "flow_submission_intent": None,
                            "reason_code": "flow_generation_timeout",
                        },
                    )
                    refresh_artifact(artifact_type)
                except (FlowImageNeedsAttention, FlowCreditExhausted, FlowAgentLimitReached) as exc:
                    logger.error(
                        "flow_reconcile media=image scene=%s state=terminal_error detail=%s",
                        scene_index,
                        exc,
                    )
                    refresh_artifact(artifact_type)
                    raise
                except FlowGenerationError as exc:
                    logger.warning(
                        "flow_reconcile media=image scene=%s state=reconcile_generation_error detail=%s; clearing receipt for retry",
                        scene_index,
                        exc,
                    )
                    submission_count = _bounded_non_negative_int(
                        current_meta.get("submission_count")
                        or current_meta.get("flow_submission_count")
                    )
                    updated_meta = _flow_failure_metadata(
                        current_meta,
                        exc,
                        stage="reconcile_image",
                        reason_code="flow_generation_error",
                    )
                    target_path = str((current_artifact or {}).get("path") or "")
                    content_hash_val = str((current_artifact or {}).get("content_hash") or "")
                    if submission_count >= MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS:
                        updated_meta["terminal"] = True
                        updated_meta["flow_receipt"] = None
                        updated_meta["flow_submission_intent"] = None
                        db.upsert_video_artifact(
                            video_id=video_id,
                            artifact_type=artifact_type,
                            path=target_path,
                            content_hash=content_hash_val,
                            status="failed",
                            mime_type="image/png",
                            metadata=updated_meta,
                        )
                        refresh_artifact(artifact_type)
                        raise FlowImageNeedsAttention(
                            f"Scene {scene_index} đạt giới hạn {MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS} lần thử tạo ảnh: {exc}",
                            reason_code="flow_max_attempts_exceeded",
                        ) from exc
                    else:
                        updated_meta["flow_receipt"] = None
                        updated_meta["flow_submission_intent"] = None
                        updated_meta["safe_prompt_used"] = True
                        db.upsert_video_artifact(
                            video_id=video_id,
                            artifact_type=artifact_type,
                            path=target_path,
                            content_hash=content_hash_val,
                            status="queued",
                            mime_type="image/png",
                            metadata=updated_meta,
                        )
                        refresh_artifact(artifact_type)
                except Exception as exc:
                    logger.warning(
                        "flow_reconcile media=image scene=%s state=reconcile_check_error detail=%s",
                        scene_index,
                        exc,
                    )
                    refresh_artifact(artifact_type)
                    current_art = artifact_snapshot.get(artifact_type) or {}
                    art_status = str(current_art.get("status") or "")
                    art_meta = current_art.get("metadata") or {}
                    if art_status != "failed" and not art_meta.get("terminal"):
                        append_pending(pending_images, exc, scene_index)

            # Phase 1B: Targeted Submission for remaining scenes that still need new prompt dispatch
            for position, scene in enumerate(scenes):
                if validated_images[position] is not None:
                    continue
                cancel_check()
                scene_index = int(scene.get("index", position))
                artifact_type = f"scene:{scene_index}"
                reference_id = str(scene.get("primary_reference_id") or "").strip()
                explicit_reference = scene.get("reference_path")
                reference_path = (
                    Path(explicit_reference)
                    if explicit_reference and Path(explicit_reference).is_file()
                    else references.get(reference_id)
                )
                if (
                    reference_id
                    and reference_path is None
                    and first_reference_position.get(reference_id) != position
                ):
                    pending_images.append({"scene_index": scene_index})
                    continue

                current_artifact = artifact_snapshot.get(artifact_type)
                current_status = str((current_artifact or {}).get("status") or "")
                image_remote, video_remote = remote_counts()
                can_advance = current_status in {"queued", "processing", "retry_wait"}
                if not can_advance and (
                    image_remote >= image_limit
                    or image_remote + video_remote >= FLOW_REMOTE_MAX_IN_FLIGHT
                ):
                    pending_images.append({"scene_index": scene_index})
                    continue

                # If this scene was already reconciled and marked pending with remaining retry_wait in Phase 1A, skip re-submitting in this pass
                if any(int(item.get("scene_index", -1)) == scene_index for item in pending_images):
                    continue
                if batch_rate_limit_delay is not None:
                    pending_images.append(
                        {
                            "scene_index": scene_index,
                            "next_retry_at": batch_rate_limit_next_retry_at,
                            "retry_delay_seconds": batch_rate_limit_delay,
                        }
                    )
                    continue

                try:
                    validation_result = await _submit_scene_image_with_model_fallback(
                        scene,
                        reference_path,
                        reference_id,
                    )
                except FlowImagePending as exc:
                    if getattr(exc, "reason_code", "") == "flow_image_rate_limit_wait":
                        delay_val = float(getattr(exc, "retry_delay_seconds", 60.0) or 60.0)
                        batch_rate_limit_delay = (
                            delay_val
                            if batch_rate_limit_delay is None
                            else max(batch_rate_limit_delay, delay_val)
                        )
                        if getattr(exc, "next_retry_at", ""):
                            batch_rate_limit_next_retry_at = str(exc.next_retry_at)
                    refresh_artifact(artifact_type)
                    append_pending(pending_images, exc, scene_index)
                    continue
                except (FlowCreditExhausted, FlowAgentLimitReached, FlowImageNeedsAttention):
                    raise
                except Exception as exc:
                    logger.warning(
                        "flow_generation media=image scene=%s state=submission_isolated_error detail=%s",
                        scene_index,
                        exc,
                    )
                    refresh_artifact(artifact_type)
                    current_art = artifact_snapshot.get(artifact_type) or {}
                    art_status = str(current_art.get("status") or "")
                    art_meta = current_art.get("metadata") or {}
                    if art_status != "failed" and not art_meta.get("terminal"):
                        append_pending(pending_images, exc, scene_index)
                    continue

                try:
                    validation = (
                        validation_result
                        if isinstance(validation_result, ValidatedImageArtifact)
                        else _validate_image_file(Path(validation_result))
                    )
                except OSError as exc:
                    logger.warning(
                        "Scene image unavailable before phase barrier for video=%s scene=%s: %s",
                        video_id,
                        scene_index,
                        security_logging.redact_sensitive(exc),
                    )
                    pending_images.append({"scene_index": scene_index})
                    continue
                refresh_artifact(artifact_type)
                image_hashes.add(validation.sha256)
                image_perceptual_hashes.append(validation.fingerprint)
                validated_images[position] = validation
                base_image_paths[position] = validation.path
                if reference_id and reference_id not in references:
                    references[reference_id] = validation.path

            pending_image_indices = {
                int(item["scene_index"])
                for item in pending_images
            }
            for position, image_path in enumerate(base_image_paths):
                validation = validated_images[position]
                try:
                    image_stat = image_path.stat() if image_path is not None else None
                    image_is_valid = bool(
                        image_path is not None
                        and validation is not None
                        and image_path == validation.path
                        and image_path.is_file()
                        and image_stat is not None
                        and image_stat.st_size == validation.size_bytes
                        and image_stat.st_mtime_ns == validation.mtime_ns
                    )
                except OSError:
                    image_is_valid = False
                if image_is_valid:
                    continue
                base_image_paths[position] = None
                validated_images[position] = None
                scene_index = int(scenes[position].get("index", position))
                art_check = artifact_snapshot.get(f"scene:{scene_index}") or {}
                art_status = str(art_check.get("status") or "")
                art_meta = art_check.get("metadata") or {}
                if art_status == "failed" or art_meta.get("terminal") is True:
                    continue
                if scene_index not in pending_image_indices:
                    pending_images.append({"scene_index": scene_index})
                    pending_image_indices.add(scene_index)

            emit_progress(
                base_image_paths,
                video_paths,
                pending_images,
                [],
                summary["fallback_count"],
                phase="images",
            )
            if pending_images:
                queued_values = [
                    str(item["queued_since"])
                    for item in pending_images
                    if item.get("queued_since")
                ]
                retry_values = [
                    str(item["next_retry_at"])
                    for item in pending_images
                    if item.get("next_retry_at")
                ]
                retry_delays = [
                    float(item["retry_delay_seconds"])
                    for item in pending_images
                    if item.get("retry_delay_seconds") is not None
                ]
                pending_image_indices = sorted(
                    {int(item["scene_index"]) for item in pending_images}
                )
                raise FlowImagePending(
                    "Google Flow còn "
                    f"{len(pending_image_indices)} ảnh đang chờ; "
                    "sẽ đối soát lại mà không gửi trùng prompt.",
                    reason_code="flow_image_batch_pending",
                    queued_since=min(queued_values) if queued_values else "",
                    pending_image_scene_indices=pending_image_indices,
                    pending_video_scene_indices=[],
                    next_retry_at=min(retry_values) if retry_values else "",
                    reconciliation_poll_count=max(
                        [
                            int(item.get("reconciliation_poll_count") or 0)
                            for item in pending_images
                        ]
                        or [0]
                    ),
                    retry_delay_seconds=min(retry_delays)
                    if retry_delays
                    else FLOW_MEDIA_RECONCILIATION_POLL_SECONDS,
                )

            missing_image_positions = [
                pos
                for pos, path in enumerate(base_image_paths)
                if path is None
            ]
            if missing_image_positions:
                first_missing_pos = missing_image_positions[0]
                first_missing_scene = int(scenes[first_missing_pos].get("index", first_missing_pos))
                art_missing = artifact_snapshot.get(f"scene:{first_missing_scene}") or {}
                err_text = str(
                    (art_missing.get("metadata") or {}).get("error")
                    or "Ảnh cảnh bị lỗi hoặc không thể tạo."
                )
                raise FlowImageNeedsAttention(
                    f"Ảnh cảnh {first_missing_scene + 1} không thể hoàn tất: {err_text}"
                )

            emit_progress(
                base_image_paths,
                video_paths,
                [],
                [],
                summary["fallback_count"],
                phase="videos",
            )
            for index, scene in enumerate(scenes):
                cancel_check()
                is_video_candidate = bool(scene.get("is_video") or scene.get("media_type") == "video")
                if fallback_static and is_video_candidate:
                    s_idx = int(scene.get("index", index))
                    if not any(f.get("scene_index") == s_idx for f in summary["fallback_scenes"]):
                        summary["fallback_scenes"].append(
                            {
                                "scene_index": s_idx,
                                "failure_stage": "user_fallback",
                                "reason_code": "fallback_static",
                            }
                        )
                    video_artifact_type = f"scene_video:{s_idx}"
                    video_art = artifact_snapshot.get(video_artifact_type)
                    if video_art and video_art.get("status") in {"queued", "retry_wait", "processing"}:
                        artifact_snapshot[video_artifact_type] = db.upsert_video_artifact(
                            video_id=video_id,
                            artifact_type=video_artifact_type,
                            path=str(video_art.get("path") or ""),
                            content_hash=str(video_art.get("content_hash") or ""),
                            status="failed",
                            mime_type="video/mp4",
                            metadata={
                                **(video_art.get("metadata") or {}),
                                "failure_stage": "user_fallback",
                                "reason_code": "fallback_static",
                                "terminal": True,
                            },
                        )
                    continue
                is_video_requested = bool(
                    enable_intro_video
                    and is_video_candidate
                )
                if not is_video_requested:
                    continue
                start_frame = base_image_paths[index]
                end_frame = (
                    base_image_paths[index + 1]
                    if index + 1 < len(base_image_paths)
                    else None
                )
                scene_index = int(scene.get("index", index))
                if start_frame is None or (
                    index + 1 < len(base_image_paths) and end_frame is None
                ):
                    pending_videos.append({"scene_index": scene_index})
                    continue
                artifact_type = f"scene_video:{scene_index}"
                current_artifact = artifact_snapshot.get(artifact_type)
                current_status = str((current_artifact or {}).get("status") or "")
                start_video_hash = (
                    validated_images[index].sha256
                    if validated_images[index]
                    else _sha256_file(start_frame)
                )
                end_video_hash = (
                    validated_images[index + 1].sha256
                    if index + 1 < len(validated_images)
                    and validated_images[index + 1]
                    else _sha256_file(end_frame)
                    if end_frame and end_frame.is_file()
                    else ""
                )
                video_negative_prompt = str(
                    settings.get("video_negative_prompt")
                    or settings.get("avoid_prompt")
                    or settings.get("negative_prompt")
                    or ""
                ).strip()
                expected_video_content_hash = _scene_video_hash(
                    video_id,
                    scene,
                    profile or {},
                    settings,
                    video_negative_prompt,
                    start_video_hash,
                    end_video_hash,
                )

                # Preflight validation: reuse valid existing scene video on disk
                existing_video_path = None
                if (
                    current_artifact
                    and current_artifact.get("content_hash")
                    == expected_video_content_hash
                    and current_artifact.get("path")
                ):
                    art_p = Path(current_artifact["path"])
                    if art_p.is_file() and art_p.stat().st_size > 1000:
                        existing_video_path = art_p
                if not existing_video_path:
                    cached_target = SCENES_DIR / (
                        f"{video_id}_{scene_index}_video_"
                        f"{expected_video_content_hash[:8]}.mp4"
                    )
                    if cached_target.is_file() and cached_target.stat().st_size > 1000:
                        existing_video_path = cached_target

                if existing_video_path and not force_new_project:
                    try:
                        probe_info = probe_scene_video(existing_video_path)
                        if probe_info and float(probe_info.get("duration_seconds") or 0) > 0.5:
                            cand_hash = _sha256_file(existing_video_path)
                            if cand_hash not in video_hashes:
                                video_paths[index] = existing_video_path
                                video_hashes.add(cand_hash)
                                summary["generated_count"] += 1
                                if current_status != "completed":
                                    expected_hash = str(
                                        (current_artifact or {}).get("content_hash") or cand_hash
                                    )
                                    recovered_target = _scene_video_target_duration(
                                        scene,
                                        settings,
                                    )
                                    recovered_source = float(
                                        probe_info.get("duration_seconds") or 0.0
                                    )
                                    recovered_shortfall = max(
                                        0.0,
                                        recovered_target - recovered_source,
                                    )
                                    try:
                                        recovered_retry_count = max(
                                            0,
                                            int(
                                                (
                                                    (current_artifact or {}).get("metadata")
                                                    or {}
                                                ).get("duration_retry_count")
                                                or 0
                                            ),
                                        )
                                    except (TypeError, ValueError):
                                        recovered_retry_count = 0
                                    recovered_metadata = {
                                        key: value
                                        for key, value in (
                                            (current_artifact or {}).get("metadata") or {}
                                        ).items()
                                        if key not in {"prompt", "action", "transcript"}
                                    }
                                    artifact_snapshot[artifact_type] = db.upsert_video_artifact(
                                        video_id=video_id,
                                        artifact_type=artifact_type,
                                        path=str(existing_video_path),
                                        content_hash=expected_hash,
                                        status="completed",
                                        mime_type="video/mp4",
                                        size_bytes=existing_video_path.stat().st_size,
                                        duration_seconds=float(probe_info.get("duration_seconds", 4.0)),
                                        width=int(probe_info.get("width", 1280)),
                                        height=int(probe_info.get("height", 720)),
                                        codecs={"video_codec": str(probe_info.get("video_codec", "h264"))},
                                        metadata={
                                            **recovered_metadata,
                                            "scene_index": max(0, scene_index),
                                            "target_duration_seconds": round(recovered_target, 3),
                                            "duration_retry_count": recovered_retry_count,
                                            "duration_quality": {
                                                "target_seconds": round(recovered_target, 3),
                                                "source_seconds": round(recovered_source, 3),
                                                "shortfall_seconds": round(recovered_shortfall, 3),
                                                "retry_count": recovered_retry_count,
                                                "requirement_met": recovered_shortfall
                                                <= VIDEO_HOLD_ONLY_MAX_SECONDS + 1e-6,
                                            },
                                            "completed_at": db.utc_now(),
                                        },
                                    )
                                record_duration_quality(
                                    scene_index,
                                    artifact_snapshot.get(artifact_type)
                                    or current_artifact,
                                )
                                logger.info(
                                    "flow_generation media=video scene=%s reused_existing_valid_video path=%s",
                                    scene_index,
                                    existing_video_path,
                                )
                                emit_progress(
                                    base_image_paths,
                                    video_paths,
                                    pending_images,
                                    pending_videos,
                                    summary["fallback_count"],
                                    phase="videos",
                                )
                                continue
                    except Exception as probe_err:
                        logger.warning(
                            "Existing scene video validation failed for video=%s scene=%s: %s",
                            video_id,
                            scene_index,
                            probe_err,
                        )

                image_remote, video_remote = remote_counts()
                can_advance = current_status in {"completed", "queued", "failed"}
                if not can_advance and (
                    video_remote >= video_limit
                    or image_remote + video_remote >= FLOW_REMOTE_MAX_IN_FLIGHT
                ):
                    pending_videos.append({"scene_index": scene_index})
                    continue
                for _model_attempt in range(1):
                    cancel_check()
                    settings["video_model"] = active_video_model
                    try:
                        video_path = await _generate_scene_video_async(
                            video_id=video_id,
                            scene=scene,
                            scene_count=len(scenes),
                            start_frame_path=start_frame,
                            end_frame_path=end_frame,
                            profile=profile or {},
                            settings=settings,
                            progress=progress,
                            cancel_check=cancel_check,
                            worker=worker,
                            force_new_project=False,
                            submit_only=True,
                            existing_video_hashes=video_hashes,
                            video_number=video_ordinal[index],
                            video_count=len(requested_positions),
                            artifact_snapshot=artifact_snapshot,
                            start_frame_hash=start_video_hash,
                            end_frame_hash=end_video_hash,
                        )
                        completed_artifact = refresh_artifact(artifact_type)
                        video_paths[index] = video_path
                        video_hashes.add(_sha256_file(video_path))
                        summary["generated_count"] += 1
                        record_duration_quality(scene_index, completed_artifact)
                        emit_progress(
                            base_image_paths,
                            video_paths,
                            pending_images,
                            pending_videos,
                            summary["fallback_count"],
                            phase="videos",
                        )
                        break
                    except Exception as exc:
                        if isinstance(exc, FlowVideoPending):
                            refresh_artifact(artifact_type)
                            append_pending(pending_videos, exc, scene_index)
                            emit_progress(
                                base_image_paths,
                                video_paths,
                                pending_images,
                                pending_videos,
                                summary["fallback_count"],
                                phase="videos",
                            )
                            break
                        refresh_artifact(artifact_type)
                        emit_progress(
                            base_image_paths,
                            video_paths,
                            pending_images,
                            pending_videos,
                            summary["fallback_count"],
                            phase="videos",
                        )
                        raise
            summary["fallback_count"] = len(summary["fallback_scenes"])
            emit_progress(
                base_image_paths,
                video_paths,
                pending_images,
                pending_videos,
                summary["fallback_count"],
                phase="videos",
            )
            if pending_images or pending_videos:
                pending_records = pending_images + pending_videos
                queued_values = [
                    str(item["queued_since"])
                    for item in pending_records
                    if item.get("queued_since")
                ]
                retry_values = [
                    str(item["next_retry_at"])
                    for item in pending_records
                    if item.get("next_retry_at")
                ]
                retry_delays = [
                    float(item["retry_delay_seconds"])
                    for item in pending_records
                    if item.get("retry_delay_seconds") is not None
                ]
                pending_image_indices = sorted(
                    {int(item["scene_index"]) for item in pending_images}
                )
                pending_video_indices = sorted(
                    {int(item["scene_index"]) for item in pending_videos}
                )
                pending_error_type = (
                    FlowVideoPending
                    if pending_video_indices and not pending_image_indices
                    else FlowImagePending
                    if pending_image_indices and not pending_video_indices
                    else FlowMediaPending
                )
                raise pending_error_type(
                    "Google Flow còn "
                    f"{len(pending_image_indices)} ảnh và {len(pending_video_indices)} video "
                    "đang chờ; sẽ đối soát lại mà không gửi trùng prompt.",
                    reason_code="flow_media_batch_pending",
                    queued_since=min(queued_values) if queued_values else "",
                    pending_scene_indices=pending_video_indices,
                    pending_image_scene_indices=pending_image_indices,
                    pending_video_scene_indices=pending_video_indices,
                    next_retry_at=min(retry_values) if retry_values else "",
                    reconciliation_poll_count=max(
                        [
                            int(item.get("reconciliation_poll_count") or 0)
                            for item in pending_records
                        ]
                        or [0]
                    ),
                    retry_delay_seconds=min(retry_delays)
                    if retry_delays
                    else FLOW_MEDIA_RECONCILIATION_POLL_SECONDS,
                )
            media_paths = [
                video_paths.get(index) or base_image_paths[index]
                for index in range(len(scenes))
            ]
            if any(path is None for path in media_paths):
                raise VideoProductionError("Flow media scheduler completed with missing scene media.")
            return {
                "media_paths": media_paths,
                "fallback_image_paths": list(base_image_paths),
                "intro_video_summary": summary,
            }

    return asyncio.run(_run_batch())


def _format_srt_time(seconds: float) -> str:
    return subtitle_layout.format_srt_time(seconds)


def _extract_script_context_for_whisper(video_id: int) -> tuple[str, dict[str, str]]:
    """Extract initial_prompt vocabulary and a canonical entity map from video script."""
    video = db.get_video(video_id) or {}
    script = str(video.get("generated_script") or "")
    title = str(video.get("generated_title") or video.get("title") or "")

    prompt_tokens: list[str] = []
    if title:
        prompt_tokens.append(title.strip())

    entity_map: dict[str, str] = {}
    if script:
        clean = re.sub(r"###\s*\[[^\]]+\]", " ", script)
        clean = re.sub(r"\[[A-Z0-9_]+\]:?", " ", clean)

        tokens = clean.split()
        current_entity: list[str] = []
        for raw_tok in tokens:
            has_boundary_punct = bool(re.search(r'''[.,!?;:"'()\[\]]$''', raw_tok))
            tok = re.sub(r"^[^\w]+|[^\w]+$", "", raw_tok)
            if tok and tok[0].isupper() and not tok.isupper():
                current_entity.append(tok)
                if has_boundary_punct:
                    if len(current_entity) >= 2:
                        full_entity = " ".join(current_entity)
                        unacc = remove_vietnamese_accents(full_entity.lower())
                        if len(unacc) >= 4 and unacc not in entity_map:
                            entity_map[unacc] = full_entity
                    current_entity = []
            else:
                if len(current_entity) >= 2:
                    full_entity = " ".join(current_entity)
                    unacc = remove_vietnamese_accents(full_entity.lower())
                    if len(unacc) >= 4 and unacc not in entity_map:
                        entity_map[unacc] = full_entity
                current_entity = []
        if len(current_entity) >= 2:
            full_entity = " ".join(current_entity)
            unacc = remove_vietnamese_accents(full_entity.lower())
            if len(unacc) >= 4 and unacc not in entity_map:
                entity_map[unacc] = full_entity

    for entity in list(entity_map.values())[:20]:
        if entity not in prompt_tokens:
            prompt_tokens.append(entity)

    initial_prompt = ", ".join(prompt_tokens)
    if len(initial_prompt) > 350:
        initial_prompt = initial_prompt[:350]

    return initial_prompt, entity_map


def _restore_script_entities(text: str, entity_map: dict[str, str]) -> str:
    """Align transcribed text tokens with canonical entities from the script."""
    if not entity_map or not text:
        return text
    restored = text
    for unacc_key, canonical in sorted(entity_map.items(), key=lambda x: -len(x[0])):
        words_count = len(unacc_key.split())
        tokens = restored.split()
        for i in range(len(tokens) - words_count + 1):
            window = " ".join(tokens[i : i + words_count])
            clean_window = re.sub(r"^[^\w]+|[^\w]+$", "", window)
            if remove_vietnamese_accents(clean_window.lower()) == unacc_key:
                prefix = window[: len(window) - len(clean_window.lstrip())]
                suffix = window[len(clean_window.rstrip()) :]
                replacement = prefix + canonical + suffix
                tokens[i : i + words_count] = [replacement] + [""] * (words_count - 1)
        restored = " ".join(t for t in tokens if t)
    return restored


def _normalize_caption_timeline_segments(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []
    normalized: list[dict] = []
    for raw_segment in value:
        if not isinstance(raw_segment, dict):
            continue
        try:
            start = max(0.0, float(raw_segment.get("start") or 0.0))
            end = max(start + 0.001, float(raw_segment.get("end") or start))
        except (TypeError, ValueError):
            continue
        text = re.sub(r"\s+", " ", str(raw_segment.get("text") or "")).strip()
        if not text:
            continue
        words: list[dict] = []
        raw_words = raw_segment.get("words")
        if isinstance(raw_words, list):
            for raw_word in raw_words:
                if not isinstance(raw_word, dict):
                    continue
                word_text = re.sub(
                    r"\s+",
                    " ",
                    str(raw_word.get("text") or raw_word.get("word") or ""),
                ).strip()
                if not word_text:
                    continue
                try:
                    word_start = max(start, float(raw_word.get("start")))
                    word_end = min(end, max(word_start + 0.001, float(raw_word.get("end"))))
                except (TypeError, ValueError):
                    words = []
                    break
                words.append(
                    {"start": word_start, "end": word_end, "text": word_text}
                )
        normalized.append(
            {"start": start, "end": end, "text": text, "words": words}
        )
    return sorted(normalized, key=lambda item: (item["start"], item["end"]))


def _load_caption_timeline(video_id: int, audio_hash: str) -> list[dict]:
    artifact = db.get_latest_video_artifact(video_id, "caption_timeline", status="ready")
    if not artifact:
        return []
    metadata = artifact.get("metadata") or {}
    path = Path(str(artifact.get("path") or ""))
    if (
        metadata.get("source_audio_sha256") != audio_hash
        or not path.is_file()
        or artifact.get("content_hash") != _sha256_file(path)
    ):
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(payload, dict) or payload.get("source_audio_sha256") != audio_hash:
        return []
    return _normalize_caption_timeline_segments(payload.get("segments"))


def _save_caption_timeline(
    *,
    video_id: int,
    audio_hash: str,
    segments: list[dict],
    source: str,
) -> Path:
    normalized = _normalize_caption_timeline_segments(segments)
    if not normalized:
        raise VideoProductionError("Timeline phiên âm không có nội dung hợp lệ.")
    payload = {
        "version": 1,
        "source_audio_sha256": audio_hash,
        "language": "vi",
        "source": source,
        "segments": normalized,
    }
    target = CAPTIONS_DIR / f"video_{video_id}_{audio_hash[:16]}_timeline_v1.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(target)
    timeline_hash = _sha256_file(target)
    db.upsert_video_artifact(
        video_id=video_id,
        artifact_type="caption_timeline",
        path=str(target),
        content_hash=timeline_hash,
        status="ready",
        mime_type="application/json",
        size_bytes=target.stat().st_size,
        metadata={
            "source_audio_sha256": audio_hash,
            "timeline_version": 1,
            "source": source,
            "segment_count": len(normalized),
        },
    )
    return target


def _timeline_from_legacy_srt(path: Path) -> list[dict]:
    return [
        {
            "start": float(cue["start"]),
            "end": float(cue["end"]),
            "text": re.sub(r"\s+", " ", str(cue["text"])).strip(),
            "words": [],
        }
        for cue in parse_srt_segments(path)
    ]


def _serialize_whisper_timeline(
    segments: list[object], entity_map: dict[str, str]
) -> list[dict]:
    timeline: list[dict] = []
    for segment in segments:
        text = re.sub(r"\s+", " ", str(getattr(segment, "text", "") or "")).strip()
        if not text:
            continue
        text = _restore_script_entities(text, entity_map) if entity_map else text
        words: list[dict] = []
        for word in getattr(segment, "words", None) or []:
            word_text = re.sub(
                r"\s+", " ", str(getattr(word, "word", "") or "")
            ).strip()
            if not word_text:
                continue
            try:
                word_start = float(getattr(word, "start"))
                word_end = float(getattr(word, "end"))
            except (TypeError, ValueError):
                words = []
                break
            words.append(
                {"start": word_start, "end": word_end, "text": word_text}
            )
        if words and entity_map:
            restored_words = _restore_script_entities(
                " ".join(str(word["text"]) for word in words), entity_map
            ).split()
            if len(restored_words) == len(words):
                for word, restored_word in zip(words, restored_words):
                    word["text"] = restored_word
            else:
                words = []
        timeline.append(
            {
                "start": float(getattr(segment, "start")),
                "end": float(getattr(segment, "end")),
                "text": text,
                "words": words,
            }
        )
    return _normalize_caption_timeline_segments(timeline)


def create_srt(audio_path: Path, video_id: int, progress) -> tuple[Path, str]:
    global _WHISPER_DEVICE, _WHISPER_MODEL
    audio_hash = _sha256_file(audio_path)
    existing = db.get_latest_video_artifact(video_id, "captions")
    existing_metadata = (existing or {}).get("metadata") or {}
    existing_path = Path(str((existing or {}).get("path") or ""))
    current_cache = bool(
        existing
        and existing.get("status") == "ready"
        and existing_path.is_file()
        and existing.get("content_hash") == _sha256_file(existing_path)
        and existing_metadata.get("source_audio_sha256") == audio_hash
        and existing_metadata.get("subtitle_profile_version")
        == subtitle_layout.SUBTITLE_PROFILE_VERSION
    )
    timeline = _load_caption_timeline(video_id, audio_hash)
    if current_cache and timeline:
        try:
            subtitle_layout.validate_srt(existing_path)
            subtitle_layout.validate_content_preserved(
                timeline, subtitle_layout.parse_srt(existing_path)
            )
        except subtitle_layout.SubtitleLayoutError:
            current_cache = False
        else:
            return existing_path, audio_hash

    timeline_source = "cached_timeline"
    if not timeline and existing_path.is_file() and (
        (existing or {}).get("content_hash") == audio_hash
        or existing_metadata.get("source_audio_sha256") == audio_hash
    ):
        timeline = _timeline_from_legacy_srt(existing_path)
        timeline_source = "legacy_srt"

    if not timeline:
        progress("Đang tạo phụ đề bằng Whisper local", "captions")
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise VideoProductionError(
                "Thiếu faster-whisper; hãy cài dependencies trước khi dựng video."
            ) from exc

        initial_prompt, entity_map = _extract_script_context_for_whisper(video_id)

        def transcribe(model, device_name="CPU"):
            transcribe_kwargs: dict[str, Any] = {
                "language": "vi",
                "vad_filter": True,
                "word_timestamps": True,
            }
            if initial_prompt:
                transcribe_kwargs["initial_prompt"] = initial_prompt
            segments, info = model.transcribe(str(audio_path), **transcribe_kwargs)
            results = []
            total_duration = getattr(info, "duration", None) or 0
            last_progress_time = 0.0
            for seg in segments:
                results.append(seg)
                now = time.monotonic()
                if now - last_progress_time >= 5.0:
                    last_progress_time = now
                    if total_duration > 0:
                        pct = min(99, int((seg.end / total_duration) * 100))
                        progress(
                            f"Đang phiên âm Whisper {device_name}: {pct}% "
                            f"({int(seg.end)}s/{int(total_duration)}s)",
                            "captions",
                        )
                    else:
                        progress(
                            f"Đang phiên âm Whisper {device_name} ({int(seg.end)}s)",
                            "captions",
                        )
            return results

        with _WHISPER_LOCK:
            if _WHISPER_MODEL is None:
                try:
                    _WHISPER_MODEL = WhisperModel(
                        "small", device="cuda", compute_type="float16"
                    )
                    _WHISPER_DEVICE = "cuda"
                except Exception:
                    try:
                        _WHISPER_MODEL = WhisperModel(
                            "small", device="cpu", compute_type="int8"
                        )
                        _WHISPER_DEVICE = "cpu"
                    except Exception as exc:
                        raise VideoProductionError(
                            "Không khởi tạo được Whisper trên GPU hoặc CPU."
                        ) from exc
            try:
                whisper_segments = transcribe(_WHISPER_MODEL, _WHISPER_DEVICE.upper())
            except Exception as exc:
                if _WHISPER_DEVICE != "cuda":
                    raise VideoProductionError("Whisper CPU tạo phụ đề thất bại.") from exc
                progress(
                    "Whisper GPU không khả dụng; đang chuyển sang CPU int8",
                    "captions",
                )
                try:
                    _WHISPER_MODEL = WhisperModel(
                        "small", device="cpu", compute_type="int8"
                    )
                    _WHISPER_DEVICE = "cpu"
                    whisper_segments = transcribe(_WHISPER_MODEL, "CPU")
                except Exception as cpu_exc:
                    raise VideoProductionError(
                        "Whisper tạo phụ đề thất bại trên cả GPU và CPU."
                    ) from cpu_exc
        timeline = _serialize_whisper_timeline(whisper_segments, entity_map)
        timeline_source = "whisper_word_timestamps"

    if not timeline:
        raise VideoProductionError("Whisper không tạo được phụ đề có nội dung.")
    _save_caption_timeline(
        video_id=video_id,
        audio_hash=audio_hash,
        segments=timeline,
        source=timeline_source,
    )
    try:
        cues = subtitle_layout.build_readable_cues(timeline)
        stats = subtitle_layout.validate_cues(cues).as_dict()
    except subtitle_layout.SubtitleLayoutError as exc:
        raise VideoProductionError(f"Phụ đề không đạt profile 2 dòng: {exc}") from exc
    target = CAPTIONS_DIR / (
        f"video_{video_id}_{audio_hash[:16]}_"
        f"{subtitle_layout.SUBTITLE_PROFILE_VERSION}.srt"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".srt.tmp")
    temporary.write_text(subtitle_layout.render_srt(cues), encoding="utf-8")
    temporary.replace(target)
    subtitle_hash = _sha256_file(target)
    db.upsert_video_artifact(
        video_id=video_id,
        artifact_type="captions",
        path=str(target),
        content_hash=subtitle_hash,
        status="ready",
        mime_type="application/x-subrip",
        size_bytes=target.stat().st_size,
        metadata={
            "language": "vi",
            "model": "small",
            "source_audio_sha256": audio_hash,
            "subtitle_profile_version": subtitle_layout.SUBTITLE_PROFILE_VERSION,
            "subtitle_render_style_version": subtitle_layout.SUBTITLE_RENDER_STYLE_VERSION,
            "timeline_source": timeline_source,
            **stats,
        },
    )
    return target, audio_hash


def _select_encoder(ffmpeg_exe: str) -> str:
    global _ENCODER
    with _ENCODER_LOCK:
        if _ENCODER:
            return _ENCODER
        command = [
            ffmpeg_exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=128x72:rate=1:duration=1",
            "-c:v",
            "h264_nvenc",
            "-f",
            "null",
            "NUL" if shutil.which("cmd") else "/dev/null",
        ]
        result = subprocess.run(command, capture_output=True, timeout=30, check=False)
        _ENCODER = "h264_nvenc" if result.returncode == 0 else "libx264"
        return _ENCODER


def _disable_hardware_encoder() -> None:
    global _ENCODER
    with _ENCODER_LOCK:
        _ENCODER = "libx264"


def _escape_subtitle_path(path: Path) -> str:
    value = str(path.resolve()).replace("\\", "/")
    value = value.replace(":", r"\:").replace("'", r"\'")
    return value


def _find_ffprobe(ffmpeg_exe: str) -> str | None:
    sibling = Path(ffmpeg_exe).with_name(
        "ffprobe.exe" if Path(ffmpeg_exe).suffix.casefold() == ".exe" else "ffprobe"
    )
    if sibling.is_file():
        return str(sibling)
    located = shutil.which("ffprobe")
    if located:
        return located
    return None


def _probe_media_with_av(path: Path) -> dict:
    try:
        import av
    except ImportError as exc:
        raise VideoProductionError(
            "Không tìm thấy ffprobe hoặc PyAV để kiểm tra media."
        ) from exc
    try:
        with av.open(str(path)) as container:
            streams = list(container.streams)
            duration = (
                float(container.duration / av.time_base)
                if container.duration is not None
                else 0.0
            )
            if duration <= 0:
                stream_durations = [
                    float(stream.duration * stream.time_base)
                    for stream in streams
                    if stream.duration is not None and stream.time_base is not None
                ]
                duration = max(stream_durations, default=0.0)
            return {
                "duration_seconds": duration,
                "streams": [
                    {
                        "codec_type": stream.type,
                        "codec_name": stream.codec_context.name,
                        "width": getattr(stream.codec_context, "width", 0),
                        "height": getattr(stream.codec_context, "height", 0),
                    }
                    for stream in streams
                ],
            }
    except (av.error.FFmpegError, OSError, ValueError) as exc:
        raise VideoProductionError("PyAV không đọc được media vừa tạo.") from exc


def probe_scene_video(path: Path, ffmpeg_exe: str | None = None) -> dict:
    """Validate a downloaded scene clip before marking its artifact completed."""
    ffprobe = _find_ffprobe(ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe())
    if ffprobe is None:
        probe = _probe_media_with_av(path)
        duration = float(probe.get("duration_seconds") or 0.0)
        streams = probe.get("streams") or []
    else:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode != 0:
            raise VideoProductionError("ffprobe không đọc được video cảnh từ Google Flow.")
        try:
            payload = json.loads(result.stdout or "{}")
            duration = float((payload.get("format") or {}).get("duration") or 0.0)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise VideoProductionError("Video cảnh có metadata thời lượng không hợp lệ.") from exc
        streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
    video_stream = next(
        (item for item in streams if item.get("codec_type") == "video"),
        None,
    )
    if not video_stream:
        raise VideoProductionError("Video cảnh từ Google Flow không có video stream.")
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    if duration <= 0 or width <= 0 or height <= 0:
        raise VideoProductionError("Video cảnh từ Google Flow không có hình hoặc thời lượng hợp lệ.")
    return {
        "duration_seconds": duration,
        "width": width,
        "height": height,
        "video_codec": str(video_stream.get("codec_name") or ""),
    }


def probe_media_duration(path: Path, ffmpeg_exe: str | None = None) -> float:
    ffprobe = _find_ffprobe(ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe())
    if ffprobe is None:
        duration = float(_probe_media_with_av(path)["duration_seconds"] or 0)
        if duration <= 0:
            raise VideoProductionError("Audio không có thời lượng hợp lệ để dựng video.")
        return duration
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        raise VideoProductionError("ffprobe không đọc được thời lượng audio.")
    try:
        duration = float((json.loads(result.stdout or "{}").get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise VideoProductionError("ffprobe trả về thời lượng audio không hợp lệ.") from exc
    if duration <= 0:
        raise VideoProductionError("Audio không có thời lượng hợp lệ để dựng video.")
    return duration


def validate_render(path: Path, expected_duration: float, ffmpeg_exe: str) -> dict:
    ffprobe = _find_ffprobe(ffmpeg_exe)
    if ffprobe is None:
        probe = _probe_media_with_av(path)
        duration = float(probe["duration_seconds"] or 0)
        streams = probe["streams"]
    else:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode != 0:
            raise VideoProductionError("ffprobe không đọc được MP4 vừa render.")
        payload = json.loads(result.stdout or "{}")
        streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
        duration = float((payload.get("format") or {}).get("duration") or 0)
    video_stream = next((item for item in streams if item.get("codec_type") == "video"), None)
    audio_stream = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if not video_stream or not audio_stream:
        raise VideoProductionError("MP4 thiếu stream hình hoặc tiếng.")
    if int(video_stream.get("width") or 0) != TARGET_WIDTH or int(
        video_stream.get("height") or 0
    ) != TARGET_HEIGHT:
        raise VideoProductionError("MP4 không đúng độ phân giải 1920x1080.")
    if duration <= 0 or abs(duration - expected_duration) > max(2.0, expected_duration * 0.01):
        raise VideoProductionError("Thời lượng MP4 lệch quá giới hạn cho phép.")
    return {
        "duration_seconds": duration,
        "video_codec": video_stream.get("codec_name") or "",
        "audio_codec": audio_stream.get("codec_name") or "",
    }


def extract_ffmpeg_error(stderr: str) -> str:
    lines = [line.strip() for line in str(stderr or "").splitlines() if line.strip()]
    markers = (
        "cannot allocate memory",
        "out of memory",
        "no space left",
        "invalid argument",
        "error while",
        "conversion failed",
        "failed",
        "error",
    )
    causes = [line for line in lines if any(marker in line.casefold() for marker in markers)]
    selected = causes[-6:] if causes else lines[-6:]
    return "\n".join(selected)[-1600:] or "FFmpeg không cung cấp chi tiết lỗi."


def _write_segment_srt(
    source_segments: list[dict], scene: dict, target: Path
) -> bool:
    scene_start = float(scene["start"])
    scene_end = float(scene["end"])
    rendered = []
    max_cap_end = max((float(c.get("end") or 0.0) for c in source_segments), default=0.0)
    for caption in source_segments:
        cap_start = float(caption["start"])
        cap_end = float(caption["end"])
        if cap_end <= scene_start or cap_start >= scene_end:
            continue
        # Deduplication: Assign each caption to the scene containing its temporal midpoint,
        # preventing duplicated subtitles across adjacent scenes when a caption crosses boundaries.
        cap_mid = (cap_start + cap_end) / 2.0
        if not (scene_start <= cap_mid < scene_end):
            # Special case for final scene to include any remaining audio captions
            if not (scene_end >= max_cap_end - 0.05 and cap_mid >= scene_start):
                continue

        start = max(scene_start, cap_start)
        end = min(scene_end, cap_end)
        if end <= start:
            continue
        rendered.append(
            f"{len(rendered) + 1}\n{_format_srt_time(start - scene_start)} --> "
            f"{_format_srt_time(end - scene_start)}\n{caption['text']}\n"
        )
    if not rendered:
        target.unlink(missing_ok=True)
        return False
    target.write_text("\n".join(rendered), encoding="utf-8")
    return True


def _segment_filter(
    *,
    scene: dict,
    scene_index: int,
    subtitle_path: Path | None,
    has_previous_image: bool = False,
) -> tuple[str, str]:
    duration = float(scene["duration"])
    frames = max(1, round(duration * TARGET_FPS))
    fade_duration = min(0.35, max(0.1, duration / 4))
    fade_out_start = max(0.0, duration - fade_duration)

    # 5-way dynamic camera motion engine (distinct zoom and panning)
    mode = scene_index % 5
    zoom_in_factor = 0.18
    zoom_out_factor = 0.18

    if mode == 0:
        # Mode 0: Zoom In Center
        z_expr = f"1.0+{zoom_in_factor}*(on/{frames})"
        x_expr = "(iw-iw/zoom)/2"
        y_expr = "(ih-ih/zoom)/2"
    elif mode == 1:
        # Mode 1: Pan Left -> Right with gentle Zoom In
        z_expr = f"1.0+{zoom_in_factor * 0.8:.3f}*(on/{frames})"
        x_expr = f"(iw-iw/zoom)*(on/{frames})"
        y_expr = "(ih-ih/zoom)/2"
    elif mode == 2:
        # Mode 2: Zoom Out Center (reveal to wide shot)
        z_expr = f"{1.0 + zoom_out_factor:.2f}-{zoom_out_factor}*(on/{frames})"
        x_expr = "(iw-iw/zoom)/2"
        y_expr = "(ih-ih/zoom)/2"
    elif mode == 3:
        # Mode 3: Pan Right -> Left with gentle Zoom In
        z_expr = f"1.0+{zoom_in_factor * 0.8:.3f}*(on/{frames})"
        x_expr = f"(iw-iw/zoom)*(1.0-on/{frames})"
        y_expr = "(ih-ih/zoom)/2"
    else:
        # Mode 4: Diagonal Pan (Bottom-Left to Top-Right)
        z_expr = f"1.0+{zoom_in_factor * 0.8:.3f}*(on/{frames})"
        x_expr = f"(iw-iw/zoom)*(on/{frames})"
        y_expr = f"(ih-ih/zoom)*(on/{frames})"

    filters = [
        f"[0:v]scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={TARGET_WIDTH}:{TARGET_HEIGHT},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:"
        f"s={TARGET_WIDTH}x{TARGET_HEIGHT}:fps={TARGET_FPS},"
        f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,"
        f"fade=t=in:st=0:d={fade_duration:.3f},"
        f"fade=t=out:st={fade_out_start:.3f}:d={fade_duration:.3f}[current]"
    ]
    output_label = "current"
    if subtitle_path is not None:
        filters.append(
            f"[{output_label}]subtitles=filename='{_escape_subtitle_path(subtitle_path)}':force_style='{subtitle_layout.SUBTITLE_FORCE_STYLE}'[out]"
        )
        output_label = "out"
    return ";".join(filters), output_label


def _video_segment_filter(
    *,
    scene: dict,
    extension_plan: dict,
    subtitle_path: Path | None,
    crop_watermark: bool = True,
) -> tuple[str, str]:
    duration = float(scene["duration"])
    source_duration = max(
        0.001,
        min(duration, float(extension_plan.get("source_duration_seconds") or duration)),
    )
    setpts_factor = max(1.0, float(extension_plan.get("setpts_factor") or 1.0))
    hold_seconds = max(0.0, float(extension_plan.get("hold_seconds") or 0.0))
    fade_duration = min(0.35, max(0.1, duration / 4))
    fade_out_start = max(0.0, duration - fade_duration)

    filters = []
    source_hold_seconds = (
        hold_seconds + VIDEO_RENDER_PAD_SECONDS
    ) / setpts_factor
    timing_filters = (
        f"fps={TARGET_FPS},"
        f"trim=duration={source_duration:.3f},"
        f"tpad=stop_mode=clone:stop_duration={source_hold_seconds:.3f},"
        f"setpts={setpts_factor:.9f}*(PTS-STARTPTS),"
        f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,"
    )
    if crop_watermark:
        # Smart Edge Crop: Crop 5% from bottom-right where Veo watermark appears, then scale back with Lanczos
        filters.append(
            f"[0:v]crop=iw*0.95:ih*0.95:0:0,"
            f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={TARGET_WIDTH}:{TARGET_HEIGHT},"
            f"{timing_filters}"
            f"fade=t=in:st=0:d={fade_duration:.3f},"
            f"fade=t=out:st={fade_out_start:.3f}:d={fade_duration:.3f}[v_clean]"
        )
    else:
        filters.append(
            f"[0:v]scale={TARGET_WIDTH}:{TARGET_HEIGHT}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={TARGET_WIDTH}:{TARGET_HEIGHT},"
            f"{timing_filters}"
            f"fade=t=in:st=0:d={fade_duration:.3f},"
            f"fade=t=out:st={fade_out_start:.3f}:d={fade_duration:.3f}[v_clean]"
        )
    output_label = "v_clean"
    if subtitle_path is not None:
        filters.append(
            f"[{output_label}]subtitles=filename='{_escape_subtitle_path(subtitle_path)}':force_style='{subtitle_layout.SUBTITLE_FORCE_STYLE}'[out]"
        )
        output_label = "out"
    return ";".join(filters), output_label


def _plan_video_extension(
    *,
    source_duration: float,
    target_duration: float,
    has_fallback_image: bool,
    preserve_video: bool = False,
) -> dict:
    """Choose a deterministic, non-looping strategy for one video segment."""
    source = float(source_duration or 0.0)
    target = float(target_duration or 0.0)
    if target <= 0:
        raise VideoProductionError("Scene video không có thời lượng đích hợp lệ.")
    if source <= 0:
        if has_fallback_image:
            return {
                "strategy": "degraded_to_image",
                "source_duration_seconds": 0.0,
                "target_duration_seconds": round(target, 3),
                "setpts_factor": 1.0,
                "hold_seconds": 0.0,
                "render_degraded_to_image": True,
                "reason_code": "video_duration_invalid",
            }
        raise VideoProductionError(
            "Clip video không có thời lượng hợp lệ và scene không có ảnh fallback."
        )

    shortage = target - source
    common = {
        "source_duration_seconds": round(source, 3),
        "target_duration_seconds": round(target, 3),
        "render_degraded_to_image": False,
        "reason_code": "",
    }
    if shortage <= VIDEO_DURATION_EPSILON_SECONDS:
        return {
            **common,
            "strategy": "trim",
            "setpts_factor": 1.0,
            "hold_seconds": 0.0,
        }
    if shortage <= VIDEO_HOLD_ONLY_MAX_SECONDS:
        return {
            **common,
            "strategy": "hold_last_frame",
            "setpts_factor": 1.0,
            "hold_seconds": round(shortage, 3),
        }

    required_factor = target / source
    if required_factor <= VIDEO_MAX_DURATION_FACTOR:
        return {
            **common,
            "strategy": "slowdown",
            "setpts_factor": round(required_factor, 9),
            "hold_seconds": 0.0,
        }

    slowed_duration = source * VIDEO_MAX_DURATION_FACTOR
    remaining = max(0.0, target - slowed_duration)
    if remaining <= VIDEO_MAX_HOLD_AFTER_SLOWDOWN_SECONDS or preserve_video:
        return {
            **common,
            "strategy": "slowdown_then_hold",
            "setpts_factor": VIDEO_MAX_DURATION_FACTOR,
            "hold_seconds": round(remaining, 3),
        }
    if has_fallback_image:
        return {
            **common,
            "strategy": "degraded_to_image",
            "setpts_factor": 1.0,
            "hold_seconds": 0.0,
            "render_degraded_to_image": True,
            "reason_code": "video_too_short_for_smooth_extension",
        }
    raise VideoProductionError(
        "Clip video quá ngắn để kéo dài mượt và scene không có ảnh fallback hợp lệ. "
        "Hãy chuẩn bị lại media để tạo manifest mới."
    )


def _summarize_video_extensions(records: list[dict]) -> dict:
    video_records = [item for item in records if item.get("input_media_type") == "video"]
    return {
        "policy_version": VIDEO_EXTENSION_POLICY_VERSION,
        "video_scene_count": len(video_records),
        "trim_count": sum(item.get("strategy") == "trim" for item in video_records),
        "hold_count": sum(
            item.get("strategy") in {"hold_last_frame", "slowdown_then_hold"}
            for item in video_records
        ),
        "slowdown_count": sum(
            item.get("strategy") in {"slowdown", "slowdown_then_hold"}
            for item in video_records
        ),
        "degraded_to_image_count": sum(
            bool(item.get("render_degraded_to_image")) for item in video_records
        ),
        "scenes": video_records,
    }


def _render_segments(
    *,
    ffmpeg_exe: str,
    encoder: str,
    video_id: int,
    scenes: list[dict],
    media_paths: list[Path] | None = None,
    image_paths: list[Path] | None = None,
    fallback_image_paths: list[Path | None] | None = None,
    srt_path: Path,
    input_hash: str,
    progress,
    cancel_check,
    crop_watermark: bool = True,
) -> tuple[list[Path], list[dict]]:
    paths = media_paths if media_paths is not None else (image_paths or [])
    fallback_paths = (
        list(fallback_image_paths)
        if fallback_image_paths is not None
        else [None] * len(paths)
    )
    if len(fallback_paths) != len(paths):
        raise VideoProductionError("Danh sách ảnh fallback không đồng bộ với media scenes.")
    segment_root = SEGMENTS_DIR / str(video_id) / input_hash[:16]
    segment_root.mkdir(parents=True, exist_ok=True)
    captions = parse_srt_segments(srt_path)
    results: list[Path] = []
    extension_records: list[dict] = []
    for index, (scene, media_path, fallback_image_path) in enumerate(
        zip(scenes, paths, fallback_paths)
    ):
        cancel_check()
        source_is_video = media_path.suffix.casefold() == ".mp4"
        extension_plan: dict | None = None
        effective_media_path = media_path
        if source_is_video:
            fallback_available = bool(
                fallback_image_path
                and Path(fallback_image_path).is_file()
                and Path(fallback_image_path).stat().st_size > 0
            )
            try:
                source_duration = float(
                    probe_scene_video(media_path, ffmpeg_exe).get("duration_seconds") or 0.0
                )
            except VideoProductionError:
                if not fallback_available:
                    raise VideoProductionError(
                        f"Clip scene {index + 1} bị lỗi và không có ảnh fallback hợp lệ."
                    )
                source_duration = 0.0
            scene_preserve = bool(
                scene.get("is_video")
                or scene.get("media_type") == "video"
                or scene.get("preserve_video", True)
            )
            extension_plan = _plan_video_extension(
                source_duration=source_duration,
                target_duration=float(scene["duration"]),
                has_fallback_image=fallback_available,
                preserve_video=scene_preserve,
            )
            if extension_plan["strategy"] == "degraded_to_image":
                effective_media_path = Path(fallback_image_path)
            extension_records.append(
                {
                    "scene_index": int(scene.get("index", index)),
                    "input_media_type": "video",
                    **extension_plan,
                }
            )
        else:
            extension_records.append(
                {
                    "scene_index": int(scene.get("index", index)),
                    "input_media_type": "image",
                    "strategy": "image",
                    "target_duration_seconds": round(float(scene["duration"]), 3),
                    "render_degraded_to_image": False,
                }
            )
        segment_path = segment_root / f"segment_{index:04d}_{encoder}.mp4"
        if segment_path.is_file() and segment_path.stat().st_size > 0:
            results.append(segment_path)
            continue
        subtitle_path = segment_root / f"segment_{index:04d}.srt"
        has_subtitles = _write_segment_srt(captions, scene, subtitle_path)
        
        is_video_input = source_is_video and extension_plan is not None and not extension_plan.get(
            "render_degraded_to_image"
        )
        command = [ffmpeg_exe, "-hide_banner", "-y"]
        
        if is_video_input:
            command.extend(["-i", str(effective_media_path)])
            filter_graph, output_label = _video_segment_filter(
                scene=scene,
                extension_plan=extension_plan,
                subtitle_path=subtitle_path if has_subtitles else None,
                crop_watermark=crop_watermark,
            )
        else:
            # Image input: loop image with zoompan
            command.extend(["-loop", "1", "-i", str(effective_media_path)])
            filter_graph, output_label = _segment_filter(
                scene=scene,
                scene_index=index,
                subtitle_path=subtitle_path if has_subtitles else None,
                has_previous_image=False,
            )
            
        temporary = segment_path.with_suffix(".mp4.tmp")
        command.extend(
            [
                "-filter_complex",
                filter_graph,
                "-map",
                f"[{output_label}]",
                "-t",
                f"{float(scene['duration']):.3f}",
                "-an",
                "-c:v",
                encoder,
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(TARGET_FPS),
                "-f",
                "mp4",
                str(temporary),
            ]
        )
        detail = ""
        if source_is_video and extension_plan is not None:
            strategy = extension_plan["strategy"]
            if strategy == "hold_last_frame":
                detail = f" (giữ frame cuối {extension_plan['hold_seconds']:.2f}s)"
            elif strategy == "slowdown":
                slowdown = (float(extension_plan["setpts_factor"]) - 1.0) * 100
                detail = f" (giảm tốc {slowdown:.1f}%)"
            elif strategy == "slowdown_then_hold":
                detail = (
                    f" (giảm tốc 10%, giữ frame cuối {extension_plan['hold_seconds']:.2f}s)"
                )
            elif strategy == "degraded_to_image":
                detail = " (clip quá ngắn, dùng ảnh scene)"
            else:
                detail = " (video)"
        progress(
            f"Đang dựng segment {index + 1}/{len(scenes)}{detail}",
            "video_render_segment",
        )
        ffmpeg_extra_kwargs = {}
        if sys.platform == "win32" and hasattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS"):
            ffmpeg_extra_kwargs["creationflags"] = subprocess.BELOW_NORMAL_PRIORITY_CLASS

        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **ffmpeg_extra_kwargs,
        )
        process_registry.register_process(f'video:{video_id}', proc)
        try:
            stdout, stderr = proc.communicate()
            result = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
        finally:
            process_registry.unregister_process(f'video:{video_id}', proc)
        if result.returncode != 0:
            temporary.unlink(missing_ok=True)
            raise VideoProductionError(
                f"FFmpeg render segment {index + 1} thất bại: "
                + extract_ffmpeg_error(result.stderr)
            )
        temporary.replace(segment_path)
        results.append(segment_path)
    return results, extension_records


def _concat_segments(
    *,
    ffmpeg_exe: str,
    segments: list[Path],
    audio_path: Path,
    temporary: Path,
    progress,
) -> None:
    concat_path = temporary.with_suffix(".concat.txt")
    video_only = temporary.with_suffix(".video.mp4")
    concat_path.write_text(
        "\n".join(
            "file '" + str(path.resolve()).replace("'", "'\\''") + "'"
            for path in segments
        ),
        encoding="utf-8",
    )
    progress("Đang ghép các segment MP4", "video_concat")
    concat_result = subprocess.run(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_path),
            "-c",
            "copy",
            str(video_only),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if concat_result.returncode != 0:
        raise VideoProductionError(
            "FFmpeg ghép segment thất bại: " + extract_ffmpeg_error(concat_result.stderr)
        )
    mux_result = subprocess.run(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-i",
            str(video_only),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            "-shortest",
            "-f",
            "mp4",
            str(temporary),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    concat_path.unlink(missing_ok=True)
    video_only.unlink(missing_ok=True)
    if mux_result.returncode != 0:
        raise VideoProductionError(
            "FFmpeg mux audio thất bại: " + extract_ffmpeg_error(mux_result.stderr)
        )


def render_video(
    *,
    video_id: int,
    audio_path: Path,
    srt_path: Path,
    scenes: list[dict],
    media_paths: list[Path] | None = None,
    image_paths: list[Path] | None = None,
    fallback_image_paths: list[Path | None] | None = None,
    input_hash: str,
    progress,
    cancel_check=lambda: None,
    crop_watermark: bool = True,
) -> dict:
    paths = media_paths if media_paths is not None else (image_paths or [])
    fallback_paths = (
        list(fallback_image_paths)
        if fallback_image_paths is not None
        else [None] * len(paths)
    )
    existing = db.get_latest_video_artifact(video_id, "final_mp4")
    if (
        existing
        and existing.get("content_hash") == input_hash
        and existing.get("status") == "ready"
        and Path(existing.get("path") or "").is_file()
    ):
        return existing
    if len(scenes) != len(paths) or not scenes:
        raise VideoProductionError("Scene plan và media không đồng bộ.")
    if len(fallback_paths) != len(paths):
        raise VideoProductionError("Scene plan và ảnh fallback không đồng bộ.")
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    encoder = _select_encoder(ffmpeg_exe)
    video = db.get_video(video_id)
    generated_script = video.get("generated_script", "") if video else ""
    slug = db.extract_generated_video_slug(
        generated_script,
        default_title=video.get("title", "") if video else "",
    )
    resolved_name = db.resolve_render_filename(video_id, slug, renders_dir=RENDERS_DIR)
    target = RENDERS_DIR / f"{resolved_name}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".mp4.tmp")
    try:
        segments, extension_records = _render_segments(
            ffmpeg_exe=ffmpeg_exe,
            encoder=encoder,
            video_id=video_id,
            scenes=scenes,
            media_paths=paths,
            fallback_image_paths=fallback_paths,
            srt_path=srt_path,
            input_hash=input_hash,
            progress=progress,
            cancel_check=cancel_check,
            crop_watermark=crop_watermark,
        )
    except VideoProductionError:
        if encoder == "libx264":
            raise
        progress(
            "Encoder phần cứng không render được; đang fallback libx264 cho toàn job",
            "video_render_segment",
        )
        _disable_hardware_encoder()
        segments, extension_records = _render_segments(
            ffmpeg_exe=ffmpeg_exe,
            encoder="libx264",
            video_id=video_id,
            scenes=scenes,
            media_paths=paths,
            fallback_image_paths=fallback_paths,
            srt_path=srt_path,
            input_hash=input_hash,
            progress=progress,
            cancel_check=cancel_check,
            crop_watermark=crop_watermark,
        )
    cancel_check()
    _concat_segments(
        ffmpeg_exe=ffmpeg_exe,
        segments=segments,
        audio_path=audio_path,
        temporary=temporary,
        progress=progress,
    )
    expected_duration = sum(float(scene["duration"]) for scene in scenes)
    details = validate_render(temporary, expected_duration, ffmpeg_exe)
    extension_summary = _summarize_video_extensions(extension_records)
    temporary.replace(target)
    # Clean up intermediate segment clips to save disk space
    try:
        segment_root = SEGMENTS_DIR / str(video_id) / input_hash[:16]
        if segment_root.exists():
            shutil.rmtree(segment_root, ignore_errors=True)
    except Exception:
        pass
    return db.upsert_video_artifact(
        video_id=video_id,
        artifact_type="final_mp4",
        path=str(target),
        content_hash=input_hash,
        status="ready",
        mime_type="video/mp4",
        size_bytes=target.stat().st_size,
        duration_seconds=details["duration_seconds"],
        width=TARGET_WIDTH,
        height=TARGET_HEIGHT,
        codecs={"video": details["video_codec"], "audio": details["audio_codec"]},
        metadata={
            "rendered_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "segment_count": len(segments),
            "video_extension": extension_summary,
            "subtitle_hash": _sha256_file(srt_path),
            "subtitle_profile_version": subtitle_layout.SUBTITLE_PROFILE_VERSION,
            "subtitle_render_style_version": subtitle_layout.SUBTITLE_RENDER_STYLE_VERSION,
        },
    )


def prepare_visual_plan_inputs(video_id: int, snapshot: dict, progress) -> dict:
    video = db.get_video(video_id)
    audio_task = db.get_audio_task(video_id)
    if not video or video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise VideoProductionError("Video không còn ở trạng thái có thể dựng.")
    if not audio_task or audio_task.get("status") != "completed" or not audio_task.get("audio_url"):
        raise VideoProductionError("Audio chưa hoàn tất nên chưa thể dựng video.")
    audio_path = materialize_audio(
        audio_task["audio_url"], video_id, audio_task["request_hash"]
    )
    duration = float(video.get("audio_duration_seconds") or 0)
    if duration <= 0:
        duration = probe_media_duration(audio_path)
        db.update_audio_duration(video_id, duration)
    srt_path, caption_hash = create_srt(audio_path, video_id, progress)
    settings = snapshot.get("image_generation_settings") or {}
    enable_intro_video = bool(settings.get("enable_intro_video", True))
    intro_target_seconds = float(settings.get("intro_scene_target_seconds", 8.0) or 8.0)
    generated_script = str(video.get("generated_script") or "")
    scene_0_source = str(
        settings.get("scene_0_source") or "from_thumbnail_without_text"
    )
    scene_0_prompt_template = str(settings.get("scene_0_prompt_template") or "")
    scene_body_prompt_template = str(settings.get("scene_body_prompt_template") or "")
    prompt_version = str(
        snapshot.get("prompt_version")
        or snapshot.get("version")
        or video.get("prompt_version")
        or ""
    )
    scene_0_thumbnail = _resolve_scene_0_thumbnail(
        generated_script,
        scene_0_source,
    )

    captions = _load_caption_timeline(video_id, caption_hash) or parse_srt_segments(srt_path)
    subtitle_hash = _sha256_file(srt_path)
    intro_end_seconds = (
        extract_intro_boundary(generated_script, captions, duration)
        if enable_intro_video
        else 0.0
    )

    windows = build_scene_windows(
        captions,
        duration,
        minimum_seconds=float(settings.get("scene_duration_min_seconds") or 25),
        target_seconds=float(settings.get("scene_duration_target_seconds") or 30),
        maximum_seconds=float(settings.get("scene_duration_max_seconds") or 35),
        intro_end_seconds=intro_end_seconds,
        intro_target_seconds=intro_target_seconds,
        enable_intro_video=enable_intro_video,
    )
    plan_hash = _calculate_visual_plan_hash(
        caption_hash=caption_hash,
        windows=windows,
        title=video.get("generated_title") or video.get("title") or "",
        style_prompt=settings.get("style_prompt") or "",
        intro_end_seconds=intro_end_seconds,
        prompt_version=prompt_version,
        scene_0_source=scene_0_source,
        scene_0_prompt_template=scene_0_prompt_template,
        scene_body_prompt_template=scene_body_prompt_template,
        scene_0_thumbnail=scene_0_thumbnail,
    )
    return {
        "video": video,
        "audio_path": audio_path,
        "srt_path": srt_path,
        "caption_hash": caption_hash,
        "subtitle_hash": subtitle_hash,
        "windows": windows,
        "plan_hash": plan_hash,
        "intro_end_seconds": intro_end_seconds,
        "prompt_version": prompt_version,
        "scene_0_source": scene_0_source,
        "scene_0_prompt_template": scene_0_prompt_template,
        "scene_body_prompt_template": scene_body_prompt_template,
        "scene_0_thumbnail": scene_0_thumbnail,
    }


def save_visual_scene_plan(video_id: int, plan_hash: str, plan: dict) -> dict:
    target = VISUAL_PLANS_DIR / f"video_{video_id}_{plan_hash[:16]}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)
    return db.upsert_video_artifact(
        video_id=video_id,
        artifact_type="visual_scene_plan",
        path=str(target),
        content_hash=plan_hash,
        status="ready",
        mime_type="application/json",
        size_bytes=target.stat().st_size,
        metadata={"scene_count": len(plan.get("scenes") or [])},
    )


def load_visual_scene_plan(video_id: int) -> tuple[dict, dict]:
    artifact = db.get_latest_video_artifact(video_id, "visual_scene_plan", "ready")
    if not artifact or not Path(artifact.get("path") or "").is_file():
        raise VideoProductionError("Chưa có kế hoạch cảnh đã kiểm tra cho video.")
    try:
        payload = json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VideoProductionError("Artifact kế hoạch cảnh không đọc được.") from exc
    if not isinstance(payload, dict):
        raise VideoProductionError("Artifact kế hoạch cảnh sai định dạng.")
    return artifact, payload


_SENSITIVE_WORDS_RE = re.compile(
    r"\b(nguy hiểm|bi kịch|nóng tính|bạo lực|cái chết|chết|giết|tự tử|tai nạn|đánh đập|máu|trả giá|xung đột gay gắt|hận thù|vũ khí|bẫy)\b",
    re.IGNORECASE,
)
_SENSITIVE_REPLACEMENTS = {
    "nguy hiểm": "thử thách",
    "bi kịch": "khó khăn",
    "nóng tính": "căng thẳng",
    "bạo lực": "mâu thuẫn",
    "cái chết": "mất mát",
    "chết": "ra đi",
    "giết": "loại bỏ",
    "tự tử": "bế tắc",
    "tai nạn": "sự cố",
    "đánh đập": "tranh cãi",
    "máu": "",
    "trả giá": "bài học",
    "xung đột gay gắt": "bất đồng",
    "hận thù": "khoảng cách",
    "vũ khí": "",
    "bẫy": "trở ngại",
}


def _sanitize_scene_prompt_context(text: str, max_chars: int = 140) -> str:
    clean = (text or "").strip()

    def _sub(m):
        w = m.group(0).lower()
        return _SENSITIVE_REPLACEMENTS.get(w, "")

    clean = _SENSITIVE_WORDS_RE.sub(_sub, clean)
    # Remove question marks, exclamation marks, and quotes that evoke typography / title banners
    clean = re.sub(r'[\?\!\"“”«»]', '', clean)
    # If text is in ALL CAPS or mostly uppercase (like a video title headline), convert to lowercase
    letters = [c for c in clean if c.isalpha()]
    if letters and (sum(1 for c in letters if c.isupper()) / len(letters)) > 0.5:
        clean = clean.lower()
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) > max_chars:
        clean = clean[:max_chars].rsplit(" ", 1)[0]
    return clean


def _sanitize_thumbnail_concept_for_scene0(raw_text: str, max_chars: int = 300) -> str:
    if not raw_text:
        return ""
    # Strip any image URL tags or URLs first
    cleaned = re.sub(r"\[IMAGE_URL:[^\]]*\]", "", raw_text)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"/api/thumbnails/\S+", "", cleaned)
    cleaned = re.sub(
        r"(?i)^(?:prompt(?:\s*(?:tiếng anh|chi tiết|hình ảnh))?|ý tưởng(?: thiết kế)?|mô tả)\s*[:：\-–—]\s*",
        "",
        cleaned.strip(),
    )
    cleaned = re.sub(
        r"(?i)\b(?:thumbnail|font chữ|màu chữ|clickbait|tiêu đề|chữ to|dòng chữ|không có chữ|có chữ|chữ nổi bật|tỷ lệ khung hình 16:9)\b",
        "",
        cleaned,
    )
    return _sanitize_scene_prompt_context(cleaned, max_chars=max_chars)


_THUMBNAIL_WITH_TEXT_SECTION_RE = re.compile(
    r"### \[(?:THUMBNAIL CÓ CHỮ|THUMBNAIL)\]\s*\n(.*?)(?=\n### \[|\Z)",
    re.DOTALL | re.IGNORECASE,
)
_THUMBNAIL_WITHOUT_TEXT_SECTION_RE = re.compile(
    r"### \[(?:THUMBNAIL KHÔNG CHỮ|THUMBNAIL_WITHOUT_TEXT|THUMBNAIL NOTEXT)\]\s*\n(.*?)(?=\n### \[|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def _resolve_scene_0_thumbnail(generated_script: str, scene_0_source: str) -> dict[str, str]:
    """Resolve the effective Scene 0 thumbnail using the same fallback order everywhere."""
    empty = {
        "variant": "",
        "section_content": "",
        "concept": "",
        "image_url": "",
        "reference_path": "",
        "reference_hash": "",
        "reference_id": "",
    }
    script = str(generated_script or "")
    source = str(scene_0_source or "from_thumbnail_without_text")
    if not script or source == "from_intro_transcript":
        return empty

    if source == "from_thumbnail_with_text":
        candidates = (
            ("with_text", _THUMBNAIL_WITH_TEXT_SECTION_RE),
            ("without_text", _THUMBNAIL_WITHOUT_TEXT_SECTION_RE),
        )
    else:
        candidates = (
            ("without_text", _THUMBNAIL_WITHOUT_TEXT_SECTION_RE),
            ("with_text", _THUMBNAIL_WITH_TEXT_SECTION_RE),
        )

    variant = ""
    section_content = ""
    for candidate_variant, pattern in candidates:
        match = pattern.search(script)
        if match:
            variant = candidate_variant
            section_content = match.group(1).strip()
            break
    if not section_content:
        return empty

    image_url = ""
    reference_path = ""
    reference_hash = ""
    reference_id = ""
    url_match = re.search(r"\[IMAGE_URL:([^\]]+)\]", section_content, re.IGNORECASE)
    if url_match:
        image_url = url_match.group(1).strip()
        image_name = Path(urllib.parse.urlparse(image_url).path).name
        candidate_path = THUMBNAILS_DIR / image_name
        if image_name and candidate_path.is_file() and candidate_path.stat().st_size > 0:
            reference_path = str(candidate_path)
            reference_hash = _sha256_file(candidate_path)
            reference_id = "thumb_anchor"

    return {
        "variant": variant,
        "section_content": section_content,
        "concept": _sanitize_thumbnail_concept_for_scene0(section_content),
        "image_url": image_url,
        "reference_path": reference_path,
        "reference_hash": reference_hash,
        "reference_id": reference_id,
    }


def _calculate_visual_plan_hash(
    *,
    caption_hash: str,
    windows: list[dict],
    title: str,
    style_prompt: str,
    intro_end_seconds: float,
    prompt_version: str,
    scene_0_source: str,
    scene_0_prompt_template: str,
    scene_body_prompt_template: str,
    scene_0_thumbnail: dict[str, str],
) -> str:
    thumbnail_cache_input = {
        key: str(scene_0_thumbnail.get(key) or "")
        for key in ("variant", "concept", "image_url", "reference_hash")
    }
    payload = {
        "schema_version": VISUAL_PLAN_HASH_SCHEMA_VERSION,
        "captions": caption_hash,
        "windows": windows,
        "title": title,
        "style": style_prompt,
        "intro_end_seconds": intro_end_seconds,
        "prompt_version": prompt_version,
        "scene_0_source": scene_0_source,
        "scene_0_prompt_template": scene_0_prompt_template,
        "scene_body_prompt_template": scene_body_prompt_template,
        "scene_0_thumbnail": thumbnail_cache_input,
    }
    return _sha256_bytes(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )


def build_default_visual_scene_plan(
    windows: list[dict],
    title: str,
    style_prompt: str = "",
    prompt_version: str = "",
    generated_script: str = "",
    scene_0_source: str = "from_thumbnail_without_text",
    scene_0_prompt_template: str = "",
    scene_body_prompt_template: str = "",
) -> dict:
    from nexus_engine.services import prompt_assets
    assets = []
    if prompt_version:
        assets = prompt_assets.list_prompt_assets(prompt_version)
    if not assets:
        try:
            from nexus_engine.paths import PROMPTS_PATH
            import json
            if PROMPTS_PATH.exists():
                p_data = json.loads(PROMPTS_PATH.read_text(encoding="utf-8"))
                active_v = p_data.get("active_version", "default")
                assets = prompt_assets.list_prompt_assets(active_v)
        except Exception:
            pass

    # Extract concise visual style (first paragraph only, max 250 chars) to prevent oversized prompts
    raw_style = (style_prompt or "").strip() or "Cinematic documentary visual style, photorealistic, 8k resolution"
    first_para = raw_style.split("\n\n")[0].split("\n")[0].strip()
    if len(first_para) > 250:
        first_para = first_para[:250].rsplit(" ", 1)[0]
    style = first_para or "Cinematic documentary visual style, photorealistic, 8k resolution"

    scene_0_thumbnail = _resolve_scene_0_thumbnail(generated_script, scene_0_source)
    clean_thumb_concept = scene_0_thumbnail["concept"]
    thumb_ref_path = scene_0_thumbnail["reference_path"]
    thumb_ref_id = scene_0_thumbnail["reference_id"]

    scenes = []
    prev_visual_actions: list[str] = []
    for w in windows:
        transcript_snippet = w.get("transcript", "").strip()
        matched = prompt_assets.match_scene_reference(transcript_snippet, assets)

        ref_id = ""
        ref_path = ""
        ref_note = ""
        if matched:
            ref_id = matched["name"]
            ref_path = matched["path"]
            ref_note = f"Depicting {matched['display_name']}. "

        # Transform raw Vietnamese transcript into rich, concrete English visual action
        visual_action = translate_transcript_to_visual_action(
            transcript_snippet,
            video_title=title,
            reference_name=matched.get("display_name") if matched else "",
            scene_index=w["index"],
            total_scenes=len(windows),
            prev_actions=prev_visual_actions,
        )
        prev_visual_actions.append(visual_action)
        context_part = f"Narrative scene: {visual_action}. " if visual_action else ""

        is_video = bool(w.get("is_video") or w.get("media_type") == "video")

        if w["index"] == 0:
            # Scene 0: Prioritize matched character/asset reference; fallback to thumbnail reference if no character matched
            if not matched and thumb_ref_path:
                ref_id = thumb_ref_id
                ref_path = thumb_ref_path
                ref_note = "Visual anchor from story thumbnail. "

            # Scene 0: Use Clean Thumbnail concept text if available and not focusing on a specific character, otherwise story hook
            if scene_0_prompt_template and scene_0_prompt_template.strip():
                custom_p = scene_0_prompt_template.strip()
                custom_p = (
                    custom_p
                    .replace("{style}", style)
                    .replace("{reference}", ref_note.strip())
                    .replace("{thumbnail_concept}", clean_thumb_concept or visual_action)
                    .replace("{action}", visual_action)
                    .replace("{scene_index}", "1")
                )
                prompt = re.sub(r"\s+", " ", custom_p).strip()
            elif not matched and clean_thumb_concept and len(clean_thumb_concept) >= 20:
                prompt = (
                    f"A cinematic movie still: {style}, opening scene hook. "
                    f"{ref_note}"
                    f"Story visual core: {clean_thumb_concept}. "
                    f"16:9 widescreen, photorealistic 8k, authentic documentary realism, clean framing without text."
                ).replace("  ", " ").strip()
            else:
                prompt = (
                    f"A cinematic movie still: {style}, dramatic opening scene hook. "
                    f"{ref_note}"
                    f"{context_part}"
                    f"16:9 widescreen, photorealistic 8k, authentic documentary realism, clean visual without text."
                ).replace("  ", " ").strip()
        elif is_video:
            # Subsequent intro video scenes: Story-aware dramatic continuation
            if scene_body_prompt_template and scene_body_prompt_template.strip():
                custom_p = scene_body_prompt_template.strip()
                custom_p = (
                    custom_p
                    .replace("{style}", style)
                    .replace("{reference}", ref_note.strip())
                    .replace("{action}", visual_action)
                    .replace("{scene_index}", str(w["index"] + 1))
                )
                prompt = re.sub(r"\s+", " ", custom_p).strip()
            else:
                prompt = (
                f"A cinematic documentary photograph: {style}, scene {w['index'] + 1} dramatic storytelling. "
                f"{ref_note}"
                f"{context_part}"
                f"16:9 widescreen still photograph, authentic realism, dramatic lighting, clean visual without text."
            ).replace("  ", " ").strip()
        else:
            # Standard body/outro scene
            if scene_body_prompt_template and scene_body_prompt_template.strip():
                custom_p = scene_body_prompt_template.strip()
                custom_p = (
                    custom_p
                    .replace("{style}", style)
                    .replace("{reference}", ref_note.strip())
                    .replace("{action}", visual_action)
                    .replace("{scene_index}", str(w["index"] + 1))
                )
                prompt = re.sub(r"\s+", " ", custom_p).strip()
            else:
                prompt = (
                f"A still photograph: {style}, scene {w['index'] + 1}. "
                f"{ref_note}"
                f"{context_part}"
                f"16:9 widescreen still photograph, authentic documentary realism, natural lighting, clean visual without text."
            ).replace("  ", " ").strip()

        scenes.append(
            {
                "index": w["index"],
                "start": w["start"],
                "end": w["end"],
                "duration": w["duration"],
                "transcript": transcript_snippet,
                "is_video": is_video,
                "media_type": "video" if is_video else "image",
                "subject": matched["display_name"] if matched else (visual_action[:60] if visual_action else f"Scene {w['index'] + 1}"),
                "action": visual_action,
                "setting": "cinematic scene",
                "era": "contemporary",
                "composition": "wide shot, 16:9 cinematic framing",
                "lighting": "cinematic lighting",
                "color": "natural tones",
                "prompt": prompt,
                "primary_reference_id": ref_id,
                "reference_path": ref_path,
            }
        )
    return {
        "visual_bible": {"title": title, "style": style},
        "scenes": scenes,
    }


def get_render_mode(snapshot: dict | None) -> str:
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    render_mode = (
        snapshot.get("render_mode")
        or (snapshot.get("image_generation_settings") or {}).get("render_mode")
        or (snapshot.get("pipeline") or {}).get("render_mode")
        or "google_flow"
    )
    return str(render_mode).strip().lower() or "google_flow"


def _body_scene_timeline_key(
    scene: dict,
    *,
    allow_video: bool = False,
) -> tuple[float, float, str] | None:
    if not allow_video and (
        scene.get("is_video") or scene.get("media_type") == "video"
    ):
        return None
    try:
        start = round(float(scene.get("start") or 0.0), 6)
        end = round(float(scene.get("end") or 0.0), 6)
    except (TypeError, ValueError):
        return None
    transcript = re.sub(r"\s+", " ", str(scene.get("transcript") or "")).strip()
    return start, end, transcript


def _preserve_unchanged_body_scene_visuals(
    previous_plan: dict | None,
    current_plan: dict,
) -> int:
    previous_scenes = (
        previous_plan.get("scenes") if isinstance(previous_plan, dict) else None
    )
    current_scenes = current_plan.get("scenes")
    if not isinstance(previous_scenes, list) or not isinstance(current_scenes, list):
        return 0
    previous_by_timeline: dict[tuple[float, float, str], list[dict]] = {}
    for scene in previous_scenes:
        if not isinstance(scene, dict):
            continue
        key = _body_scene_timeline_key(scene)
        if key is not None:
            previous_by_timeline.setdefault(key, []).append(scene)

    preserved = 0
    visual_fields = (
        "subject",
        "action",
        "setting",
        "era",
        "composition",
        "lighting",
        "color",
        "prompt",
        "primary_reference_id",
        "reference_path",
    )
    for scene in current_scenes:
        if not isinstance(scene, dict):
            continue
        key = _body_scene_timeline_key(scene)
        candidates = previous_by_timeline.get(key) if key is not None else None
        if not candidates or len(candidates) != 1:
            continue
        previous_scene = candidates[0]
        for field in visual_fields:
            scene[field] = previous_scene.get(field, "")
        preserved += 1
    return preserved


def _load_or_build_visual_scene_plan(
    video_id: int,
    snapshot: dict,
    prepared: dict,
    *,
    force_new_project: bool,
) -> dict:
    plan_payload = None
    previous_plan_payload = None
    if not force_new_project:
        try:
            plan_artifact, loaded_payload = load_visual_scene_plan(video_id)
            previous_plan_payload = loaded_payload
            if plan_artifact.get("content_hash") == prepared["plan_hash"]:
                plan_payload = loaded_payload
        except VideoProductionError:
            plan_payload = None

    if plan_payload is None:
        video = prepared["video"]
        title = video.get("generated_title") or video.get("title") or ""
        settings = snapshot.get("image_generation_settings") or {}
        prompt_version = str(
            prepared.get("prompt_version")
            or snapshot.get("prompt_version")
            or snapshot.get("version")
            or video.get("prompt_version")
            or ""
        )
        plan_payload = build_default_visual_scene_plan(
            prepared["windows"],
            title,
            settings.get("style_prompt") or "",
            prompt_version=prompt_version,
            generated_script=video.get("generated_script") or "",
            scene_0_source=str(
                prepared.get("scene_0_source")
                or settings.get("scene_0_source")
                or "from_thumbnail_without_text"
            ),
            scene_0_prompt_template=str(
                prepared.get("scene_0_prompt_template")
                or settings.get("scene_0_prompt_template")
                or ""
            ),
            scene_body_prompt_template=str(
                prepared.get("scene_body_prompt_template")
                or settings.get("scene_body_prompt_template")
                or ""
            ),
        )
        preserved_body_scenes = _preserve_unchanged_body_scene_visuals(
            previous_plan_payload,
            plan_payload,
        )
        if preserved_body_scenes:
            logger.info(
                "Preserved %d unchanged body scene visuals while rebuilding video=%s plan",
                preserved_body_scenes,
                video_id,
            )
        save_visual_scene_plan(video_id, prepared["plan_hash"], plan_payload)

    return validate_visual_scene_plan(plan_payload, prepared["windows"])


def save_flow_media_manifest(
    video_id: int,
    *,
    plan_hash: str,
    caption_hash: str,
    scenes: list[dict],
    visual_bible: dict,
    media_paths: list[Path],
    fallback_image_paths: list[Path | None] | None = None,
    intro_video_summary: dict | None = None,
) -> dict:
    if len(scenes) != len(media_paths) or not scenes:
        raise VideoProductionError("Scene plan và media Google Flow không đồng bộ.")
    fallback_paths = (
        list(fallback_image_paths)
        if fallback_image_paths is not None
        else [None] * len(media_paths)
    )
    if len(fallback_paths) != len(media_paths):
        raise VideoProductionError("Ảnh fallback Google Flow không đồng bộ với media.")
    summary = _normalize_intro_video_summary(intro_video_summary)
    fallback_by_scene = {
        int(item["scene_index"]): str(item["reason_code"])
        for item in summary["fallback_scenes"]
    }
    media = []
    for scene, media_path, fallback_image_path in zip(
        scenes, media_paths, fallback_paths
    ):
        path = Path(media_path)
        if not path.is_file() or path.stat().st_size <= 0:
            raise VideoProductionError(
                f"Media cảnh {int(scene.get('index', 0)) + 1} không tồn tại."
            )
        scene_index = int(scene.get("index", len(media)))
        requested_video = bool(
            summary["enabled"]
            and (scene.get("is_video") or scene.get("media_type") == "video")
        )
        resolved_video = path.suffix.casefold() == ".mp4"
        entry = {
            "scene_index": scene_index,
            "path": str(path),
            "sha256": _sha256_file(path),
            "requested_media_type": "video" if requested_video else "image",
            "resolved_media_type": "video" if resolved_video else "image",
            "fallback_reason_code": fallback_by_scene.get(scene_index, ""),
        }
        if resolved_video and fallback_image_path is not None:
            image_path = Path(fallback_image_path)
            if not image_path.is_file() or image_path.stat().st_size <= 0:
                raise VideoProductionError(
                    f"Ảnh nguồn cảnh {scene_index + 1} không tồn tại để fallback render."
                )
            entry["fallback_image"] = {
                "path": str(image_path),
                "sha256": _sha256_file(image_path),
            }
        media.append(entry)

    manifest = {
        "version": 3,
        "video_id": video_id,
        "plan_hash": plan_hash,
        "caption_hash": caption_hash,
        "media": media,
        "visual_bible": visual_bible,
        "intro_video_summary": summary,
    }
    serialized = json.dumps(
        manifest,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    manifest_bytes = serialized.encode("utf-8")
    manifest_hash = _sha256_bytes(manifest_bytes)
    target = VISUAL_PLANS_DIR / f"video_{video_id}_{plan_hash[:16]}.media.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".json.tmp")
    temporary.write_bytes(manifest_bytes)
    temporary.replace(target)
    artifact = db.upsert_video_artifact(
        video_id=video_id,
        artifact_type="flow_media_manifest",
        path=str(target),
        content_hash=manifest_hash,
        status="ready",
        mime_type="application/json",
        size_bytes=target.stat().st_size,
        metadata={
            "plan_hash": plan_hash,
            "scene_count": len(scenes),
            "intro_video_summary": summary,
        },
    )
    return {"artifact": artifact, "manifest": manifest}


def _normalize_intro_video_summary(value: dict | None) -> dict:
    source = value if isinstance(value, dict) else {}

    def nonnegative_int(raw_value: object) -> int:
        try:
            return max(0, int(raw_value or 0))
        except (TypeError, ValueError):
            return 0

    def positive_float(raw_value: object) -> float | None:
        try:
            normalized = float(raw_value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(normalized) or normalized <= 0:
            return None
        return round(normalized, 3)

    fallback_scenes = []
    for item in source.get("fallback_scenes") or []:
        if not isinstance(item, dict):
            continue
        reason_code = str(item.get("reason_code") or "video_generation_failed").casefold()
        failure_stage = str(item.get("failure_stage") or "video_generation").casefold()
        if not re.fullmatch(r"[a-z0-9_]+", reason_code):
            reason_code = "video_generation_failed"
        if not re.fullmatch(r"[a-z0-9_]+", failure_stage):
            failure_stage = "video_generation"
        try:
            scene_index = max(0, int(item.get("scene_index", 0)))
        except (TypeError, ValueError):
            continue
        fallback_scenes.append(
            {
                "scene_index": scene_index,
                "failure_stage": failure_stage,
                "reason_code": reason_code,
            }
        )
    requested_count = nonnegative_int(source.get("requested_count"))
    generated_count = nonnegative_int(source.get("generated_count"))
    fallback_count = len(fallback_scenes)
    short_clip_scenes = []
    for item in source.get("short_clip_scenes") or []:
        if not isinstance(item, dict):
            continue
        target_seconds = positive_float(item.get("target_seconds"))
        source_seconds = positive_float(item.get("source_seconds"))
        if target_seconds is None or source_seconds is None:
            continue
        short_clip_scenes.append(
            {
                "scene_index": nonnegative_int(item.get("scene_index")),
                "target_seconds": target_seconds,
                "source_seconds": source_seconds,
                "retry_count": nonnegative_int(item.get("retry_count")),
            }
        )
    return {
        "enabled": bool(source.get("enabled", False)),
        "requested_count": requested_count,
        "generated_count": min(generated_count, requested_count),
        "fallback_count": fallback_count,
        "fallback_scenes": fallback_scenes,
        "duration_retry_count": nonnegative_int(
            source.get("duration_retry_count")
        ),
        "short_clip_count": len(short_clip_scenes),
        "short_clip_scenes": short_clip_scenes,
    }


def load_flow_media_manifest(video_id: int) -> tuple[dict, dict]:
    artifact = db.get_latest_video_artifact(
        video_id,
        "flow_media_manifest",
        "ready",
    )
    path = Path((artifact or {}).get("path") or "")
    if not artifact or not path.is_file():
        raise VideoProductionError("Media Google Flow chưa sẵn sàng để dựng MP4.")
    try:
        manifest_bytes = path.read_bytes()
        payload = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VideoProductionError("Manifest media Google Flow không đọc được.") from exc
    except UnicodeDecodeError as exc:
        raise VideoProductionError("Manifest media Google Flow sai mã hóa.") from exc
    if _sha256_bytes(manifest_bytes) != str(artifact.get("content_hash") or ""):
        raise VideoProductionError("Manifest media Google Flow đã bị thay đổi.")
    if not isinstance(payload, dict) or not isinstance(payload.get("media"), list):
        raise VideoProductionError("Manifest media Google Flow sai định dạng.")
    if int(payload.get("video_id") or 0) != video_id:
        raise VideoProductionError("Manifest media Google Flow trỏ sai video.")
    try:
        version = int(payload.get("version") or 1)
    except (TypeError, ValueError) as exc:
        raise VideoProductionError("Manifest media Google Flow sai phiên bản.") from exc
    if version == 1:
        generated_count = sum(
            1
            for entry in payload["media"]
            if isinstance(entry, dict)
            and Path(str(entry.get("path") or "")).suffix.casefold() == ".mp4"
        )
        payload["intro_video_summary"] = _normalize_intro_video_summary(
            {
                "enabled": generated_count > 0,
                "requested_count": generated_count,
                "generated_count": generated_count,
                "fallback_scenes": [],
            }
        )
        for entry in payload["media"]:
            if not isinstance(entry, dict):
                raise VideoProductionError("Manifest media Google Flow sai entry.")
            resolved_type = (
                "video"
                if Path(str(entry.get("path") or "")).suffix.casefold() == ".mp4"
                else "image"
            )
            entry.setdefault("requested_media_type", resolved_type)
            entry.setdefault("resolved_media_type", resolved_type)
            entry.setdefault("fallback_reason_code", "")
    else:
        payload["intro_video_summary"] = _normalize_intro_video_summary(
            payload.get("intro_video_summary")
        )
    return artifact, payload


def prepare_google_flow_media(
    video_id: int,
    snapshot: dict,
    progress,
    cancel_check,
    force_new_project: bool = False,
    force_new_flow_project: bool = False,
    flow_video_pending_since: str = "",
    fallback_static: bool = False,
) -> dict:
    try:
        existing_final = db.get_latest_video_artifact(video_id, "final_mp4", status="ready")
    except Exception:
        existing_final = None
    if existing_final and Path(existing_final.get("path") or "").is_file():
        logger.info(
            "Video %s đã có final_mp4 hoàn tất; bỏ qua prepare_google_flow_media.",
            video_id,
        )
        _, manifest = load_flow_media_manifest(video_id)
        return {
            "manifest_artifact": db.get_latest_video_artifact(video_id, "flow_media_manifest") or {},
            "plan_hash": manifest.get("plan_hash") or "",
            "scene_count": len(manifest.get("media") or []),
            "intro_video_summary": manifest.get("intro_video_summary") or {},
        }
    prepared = prepare_visual_plan_inputs(video_id, snapshot, progress)
    if force_new_project:
        logger.info(
            "force_new_project is True: Purging all scene artifacts for video %s",
            video_id,
        )
        purge_all_scene_artifacts(video_id)
    validated_plan = _load_or_build_visual_scene_plan(
        video_id,
        snapshot,
        prepared,
        force_new_project=force_new_project,
    )
    scenes = validated_plan["scenes"]
    runtime_settings = dict(snapshot.get("image_generation_settings") or {})
    if flow_video_pending_since:
        runtime_settings["_flow_video_pending_since"] = flow_video_pending_since
    if fallback_static:
        runtime_settings["fallback_static"] = True
    media_result = generate_scene_media(
        video_id=video_id,
        scenes=scenes,
        settings=runtime_settings,
        progress=progress,
        cancel_check=cancel_check,
        force_new_project=force_new_project,
        force_new_flow_project=force_new_flow_project,
    )
    media_paths = media_result["media_paths"]
    fallback_image_paths = media_result.get("fallback_image_paths") or [
        None
    ] * len(media_paths)
    intro_video_summary = _normalize_intro_video_summary(
        media_result.get("intro_video_summary")
    )
    cancel_check()
    saved = save_flow_media_manifest(
        video_id,
        plan_hash=prepared["plan_hash"],
        caption_hash=prepared["caption_hash"],
        scenes=scenes,
        visual_bible=validated_plan["visual_bible"],
        media_paths=media_paths,
        fallback_image_paths=fallback_image_paths,
        intro_video_summary=intro_video_summary,
    )
    progress("Media Google Flow đã sẵn sàng để dựng MP4", "flow_media_ready")
    return {
        "manifest_artifact": saved["artifact"],
        "plan_hash": prepared["plan_hash"],
        "scene_count": len(scenes),
        "intro_video_summary": intro_video_summary,
    }


def materialize_flow_media_manifest_with_fallbacks(
    video_id: int,
    snapshot: dict | None = None,
    progress=None,
) -> dict:
    """Tạo hoặc khôi phục flow_media_manifest từ các scene image và video clip sẵn có trên đĩa.

    Tất cả các cảnh intro yêu cầu video mà chưa hoàn tất hoặc bị lỗi sẽ được
    fallback sang ảnh tĩnh tương ứng, cho phép dựng MP4 ngay lập tức mà không
    cần đợi đối soát thêm.
    """
    if progress is None:
        progress = lambda *a, **kw: None

    if not snapshot:
        video = db.get_video(video_id)
        prompt_version = (video or {}).get("prompt_version") or ""
        from nexus_engine.main import _get_prompt_production_snapshot
        snapshot = _get_prompt_production_snapshot(prompt_version)

    prepared = prepare_visual_plan_inputs(video_id, snapshot, progress)
    plan_artifact, plan_payload = load_visual_scene_plan(video_id)
    if plan_artifact.get("content_hash") != prepared["plan_hash"]:
        raise VideoProductionError(
            "Kế hoạch cảnh đã thay đổi; không thể tạo manifest Google Flow."
        )
    validated_plan = validate_visual_scene_plan(
        plan_payload,
        prepared["windows"],
    )
    scenes = validated_plan["scenes"]
    if not scenes:
        raise VideoProductionError("Kế hoạch cảnh không có dữ liệu phân cảnh.")

    artifacts = db.list_video_artifacts(video_id)
    artifact_map = {str(a.get("artifact_type") or ""): a for a in artifacts}

    media_paths: list[Path] = []
    fallback_image_paths: list[Path | None] = []
    fallback_scenes: list[dict] = []
    requested_count = 0
    generated_count = 0

    for idx, scene in enumerate(scenes):
        scene_index = int(scene.get("index", idx))
        img_art = artifact_map.get(f"scene:{scene_index}")
        img_path = Path(img_art.get("path") or "") if img_art else None
        if not img_path or not img_path.is_file() or img_path.stat().st_size <= 0:
            raise VideoProductionError(
                f"Cảnh {scene_index + 1} chưa có ảnh cơ sở hợp lệ trên đĩa; không thể dựng MP4."
            )

        is_video_scene = bool(scene.get("is_video") or scene.get("media_type") == "video")
        if is_video_scene:
            requested_count += 1
            vid_art = artifact_map.get(f"scene_video:{scene_index}")
            vid_path = Path(vid_art.get("path") or "") if vid_art else None
            has_valid_video = bool(
                vid_art
                and vid_art.get("status") == "completed"
                and vid_path
                and vid_path.is_file()
                and vid_path.stat().st_size > 0
            )
            if has_valid_video:
                generated_count += 1
                media_paths.append(vid_path)
                fallback_image_paths.append(img_path)
            else:
                media_paths.append(img_path)
                fallback_image_paths.append(img_path)
                fallback_scenes.append(
                    {
                        "scene_index": scene_index,
                        "failure_stage": "user_fallback",
                        "reason_code": "user_accepted_fallback",
                    }
                )
                if vid_art and vid_art.get("status") in {"queued", "running", "retry_wait", "processing"}:
                    db.upsert_video_artifact(
                        video_id=video_id,
                        artifact_type=f"scene_video:{scene_index}",
                        path=str(vid_art.get("path") or ""),
                        content_hash=str(vid_art.get("content_hash") or ""),
                        status="failed",
                        mime_type="video/mp4",
                        metadata={
                            **(vid_art.get("metadata") or {}),
                            "failure_stage": "user_fallback",
                            "reason_code": "user_accepted_fallback",
                            "terminal": True,
                        },
                    )
        else:
            media_paths.append(img_path)
            fallback_image_paths.append(None)

    intro_video_summary = _normalize_intro_video_summary(
        {
            "enabled": requested_count > 0,
            "requested_count": requested_count,
            "generated_count": generated_count,
            "fallback_count": len(fallback_scenes),
            "fallback_scenes": fallback_scenes,
        }
    )

    saved = save_flow_media_manifest(
        video_id=video_id,
        plan_hash=prepared["plan_hash"],
        caption_hash=prepared["caption_hash"],
        scenes=scenes,
        visual_bible=validated_plan.get("visual_bible") or {},
        media_paths=media_paths,
        fallback_image_paths=fallback_image_paths,
        intro_video_summary=intro_video_summary,
    )
    progress("Đã tổng hợp manifest media sẵn sàng dựng MP4", "flow_media_ready")
    return {
        "manifest_artifact": saved["artifact"],
        "manifest": saved["manifest"],
        "plan_hash": prepared["plan_hash"],
        "scene_count": len(scenes),
        "intro_video_summary": intro_video_summary,
    }


def render_prepared_google_flow_video(
    video_id: int,
    snapshot: dict,
    progress,
    cancel_check,
) -> dict:
    prepared = prepare_visual_plan_inputs(video_id, snapshot, progress)
    plan_artifact, plan_payload = load_visual_scene_plan(video_id)
    if plan_artifact.get("content_hash") != prepared["plan_hash"]:
        raise VideoProductionError(
            "Kế hoạch cảnh đã thay đổi; cần tạo lại media Google Flow trước khi render."
        )
    validated_plan = validate_visual_scene_plan(
        plan_payload,
        prepared["windows"],
    )
    try:
        _, manifest = load_flow_media_manifest(video_id)
    except VideoProductionError:
        manifest = None

    if (
        not manifest
        or manifest.get("plan_hash") != prepared["plan_hash"]
        or manifest.get("caption_hash") != prepared["caption_hash"]
    ):
        logger.info(
            "flow_media_manifest chưa sẵn sàng hoặc không khớp hash cho video %s; tự động dựng manifest từ scene artifacts.",
            video_id,
        )
        materialized = materialize_flow_media_manifest_with_fallbacks(
            video_id=video_id,
            snapshot=snapshot,
            progress=progress,
        )
        manifest = materialized["manifest"]

    scenes = validated_plan["scenes"]
    media_entries = manifest.get("media") or []
    if len(media_entries) != len(scenes):
        raise VideoProductionError("Manifest media thiếu hoặc thừa cảnh.")
    media_paths: list[Path] = []
    media_hashes: list[str] = []
    fallback_image_paths: list[Path | None] = []
    fallback_image_hashes: list[str] = []
    for scene, entry in zip(scenes, media_entries):
        expected_index = int(scene.get("index", len(media_paths)))
        if int(entry.get("scene_index", -1)) != expected_index:
            raise VideoProductionError("Manifest media sai thứ tự cảnh.")
        path = Path(str(entry.get("path") or ""))
        if not path.is_file() or path.stat().st_size <= 0:
            raise VideoProductionError(
                f"Media cảnh {expected_index + 1} không còn tồn tại."
            )
        actual_hash = _sha256_file(path)
        if actual_hash != str(entry.get("sha256") or ""):
            raise VideoProductionError(
                f"Media cảnh {expected_index + 1} đã thay đổi sau khi tạo."
            )
        media_paths.append(path)
        media_hashes.append(actual_hash)
        fallback_path: Path | None = None
        fallback_hash = ""
        fallback_entry = entry.get("fallback_image")
        if isinstance(fallback_entry, dict):
            declared_hash = str(fallback_entry.get("sha256") or "")
            candidate = Path(str(fallback_entry.get("path") or ""))
            fallback_hash = declared_hash
            if (
                candidate.is_file()
                and candidate.stat().st_size > 0
                and declared_hash
                and _sha256_file(candidate) == declared_hash
            ):
                fallback_path = candidate
            else:
                fallback_hash = f"invalid:{declared_hash}"
        fallback_image_paths.append(fallback_path)
        fallback_image_hashes.append(fallback_hash)

    cancel_check()
    input_hash = _sha256_bytes(
        json.dumps(
            {
                "audio": _sha256_file(prepared["audio_path"]),
                "captions": prepared.get("subtitle_hash")
                or _sha256_file(prepared["srt_path"]),
                "scenes": media_hashes,
                "fallback_images": fallback_image_hashes,
                "plan": scenes,
                "visual_bible": validated_plan["visual_bible"],
                "render": {
                    "width": TARGET_WIDTH,
                    "height": TARGET_HEIGHT,
                    "fps": TARGET_FPS,
                    "video_extension_policy": VIDEO_EXTENSION_POLICY_VERSION,
                    "subtitle_render_style_version": subtitle_layout.SUBTITLE_RENDER_STYLE_VERSION,
                },
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    )
    settings = snapshot.get("image_generation_settings") or {}
    artifact = render_video(
        video_id=video_id,
        audio_path=prepared["audio_path"],
        srt_path=prepared["srt_path"],
        scenes=scenes,
        media_paths=media_paths,
        fallback_image_paths=fallback_image_paths,
        input_hash=input_hash,
        progress=progress,
        cancel_check=cancel_check,
        crop_watermark=bool(settings.get("intro_crop_watermark", True)),
    )
    return {
        "artifact": artifact,
        "captions_path": str(prepared["srt_path"]),
        "scenes": scenes,
        "visual_bible": validated_plan["visual_bible"],
        "intro_video_summary": _normalize_intro_video_summary(
            manifest.get("intro_video_summary")
        ),
    }


def produce_video(
    video_id: int,
    snapshot: dict,
    progress,
    cancel_check,
    force_new_project: bool = False,
) -> dict:
    """Compatibility wrapper; durable workers use the two explicit phases."""
    if get_render_mode(snapshot) == "stock_video":
        from nexus_engine.services import stock_video_renderer

        return stock_video_renderer.produce_stock_video(
            video_id=video_id,
            snapshot=snapshot,
            progress=progress,
            cancel_check=cancel_check,
            force_new_project=force_new_project,
        )

    prepare_google_flow_media(
        video_id,
        snapshot,
        progress,
        cancel_check,
        force_new_project=force_new_project,
    )
    return render_prepared_google_flow_video(
        video_id,
        snapshot,
        progress,
        cancel_check,
    )
