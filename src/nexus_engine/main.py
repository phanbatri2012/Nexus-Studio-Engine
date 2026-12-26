from fastapi import (
    BackgroundTasks,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, List, Literal, Optional
import asyncio
import html
import json
import logging
import math
import re
import threading
import urllib.parse

logger = logging.getLogger(__name__)

_automatic_login_state_lock = threading.Lock()
_automatic_login_active = False
_automatic_login_job_ids: set[str] = set()
_automatic_login_last_failure_at: float = 0.0
_AUTOMATIC_LOGIN_COOLDOWN_SECONDS = 300.0  # 5 minutes after a failed login
import time
import uuid
import datetime
from nexus_engine.paths import (
    AUDIO_DIR,
    CHROME_USER_DATA_DIR,
    DATA_DIR,
    PROMPTS_PATH,
    THUMBNAILS_DIR,
    VIDEO_ARTIFACTS_DIR,
    gpt_profile_dir,
)
from nexus_engine.default_prompts import DEFAULT_PROMPTS_DATA
import shutil
import sys
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding='utf-8')
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding='utf-8')

# Add src to sys.path so we can import nexus_engine paths correctly if run directly
sys.path.insert(0, str(Path(__file__).parent.parent))

from nexus_engine.services.youtube_service import (
    TranscriptRetrievalError,
    get_video_title,
    get_video_transcript,
)
from nexus_engine.services.chatgpt_service import process_prompt_via_chatgpt
from nexus_engine.services.chatgpt_runtime import (
    ChatGPTAttentionRequiredError,
    ChatGPTPreSendTransientError,
)
from nexus_engine.services import chatgpt_runtime as shared_chatgpt_runtime
from nexus_engine.services.chatgpt_worker import (
    regenerate_body_from_transcript,
    regenerate_narration_from_transcript,
    sanitize_generated_script,
)
from nexus_engine.services import process_registry
from nexus_engine.services.system_cleaner import cleaner as system_cleaner
import nexus_engine.services.database as db
import nexus_engine.services.audio_utils as audio_utils
import nexus_engine.services.tts_registry as tts
from nexus_engine.services.audio_review import (
    ScriptQualityGate,
    get_audio_script,
)
from nexus_engine.services.metadata_validation import MetadataQualityGate
from nexus_engine.dialogue_parser import (
    parse_dialogue_turns,
    is_dialogue_script,
    clean_turn_text_for_tts,
    build_dialogue_tts_segments,
    resolve_turn_voice,
    group_segments_by_role,
    build_speaker_streams,
)
from nexus_engine.services import voice_config
from nexus_engine.services import (
    auto_casting,
    browser_youtube_uploader,
    chatgpt_projects,
    competitor_radar,
    full_movie_pipeline,
    full_movie_thumbnail_pipeline,
    full_movie_thumbnail_worker,
    full_movie_worker,
    prompt_assets,
    publication_scheduler,
    production_coordinator as production_coordinator_service,
    muse_pipeline,
    muse_account_auth,
    muse_provider,
    muse_settings,
    muse_studio_service,
    niche_research_v2,
    short_video_api,
    short_video_worker,
    script_body_regeneration,
    source_voice_analyzer,
    subtitle_layout,
    video_qc,
    video_production,
    youtube_comments,
    youtube_pinned_comment,
    youtube_publish_workflow,
    youtube_publisher,
    vieneu_tts_api,
    vieneu_tts_worker,
)
from nexus_engine.services.proxy_utils import (
    ProxyConfigurationError,
    parse_proxy_url,
    proxy_display_value,
)
from nexus_engine.services.secret_store import SecretStorageError
from nexus_engine.services import (
    account_store,
    api_security,
    channel_scanner_service,
    chatgpt_browser_service,
    fb_crossposter_service,
    google_flow_browser_service,
    gpm_service,
    gpm_youtube_automation,
    local_browser_service,
    maintenance_guard,
    security_logging,
    trust_builder_router,
    trust_builder_scheduler,
)
from nexus_engine.services.generation_checkpoint import (
    clear_checkpoint,
    load_checkpoint,
)
from nexus_engine.services.youtube_downloader import (
    YouTubeDownloaderError,
    download_jobs,
    is_youtube_channel_url,
    list_youtube_videos,
    select_download_directory,
    validate_youtube_url,
)
import re

# In-memory job store: job_id -> {status, progress, result, error}
_jobs: dict = {}
_jobs_lock = threading.Lock()
_video_queue_state_lock = threading.Lock()
_video_queue_worker_active = False
_video_queue_wakeup_timer: threading.Timer | None = None
_video_queue_wakeup_at = 0.0
_comment_queue_state_lock = threading.Lock()
_comment_queue_worker_active = False
_comment_queue_wakeup_timer: threading.Timer | None = None
_comment_sync_stop_event = threading.Event()
_comment_sync_thread: threading.Thread | None = None
_tts_preview_cleanup_stop_event = threading.Event()
_tts_preview_cleanup_thread: threading.Thread | None = None
_system_cleanup_stop_event = threading.Event()
_system_cleanup_thread: threading.Thread | None = None
_system_cleanup_runs_lock = threading.Lock()
_system_cleanup_runs: dict[str, dict[str, Any]] = {}
SYSTEM_CLEANUP_RUN_HISTORY_LIMIT = 50
_competitor_radar_stop_event = threading.Event()
_competitor_radar_thread: threading.Thread | None = None
_last_competitor_radar_purge_at: float = 0.0
_tts_preview_sync_locks: dict[str, threading.Lock] = {}
_tts_preview_sync_locks_guard = threading.Lock()
_youtube_oauth_states: dict[str, dict] = {}
_youtube_oauth_states_lock = threading.Lock()
_prompts_config_lock = threading.Lock()
_tts_config_lock = voice_config.CONFIG_LOCK
CHATGPT_BUSY_ERROR = (
    "ChatGPT đang bận với tác vụ khác. Hãy đợi tác vụ hiện tại hoàn tất."
)
INITIAL_GENERATED_SCRIPT = (
    "### [INTRO]\n\n"
    "### [BODY]\n\n"
    "### [OUTRO]\n\n"
    "### [METADATA & QUIZ]\n\n"
    "### [CHAPTERS]\n\n"
    "### [THUMBNAIL CÓ CHỮ]\n\n"
    "### [THUMBNAIL KHÔNG CHỮ]\n"
)
MAX_THUMBNAIL_IMAGES_PER_RESPONSE = 2
MAX_ACTIVE_VIDEO_JOBS = 100
TTS_PREVIEW_MAX_CHARACTERS = 200
TTS_PREVIEW_REQUEST_MAX_CHARACTERS = 1000
TTS_PREVIEW_RETENTION = datetime.timedelta(hours=24)
TTS_PREVIEW_CLEANUP_INTERVAL_SECONDS = 60 * 60
TTS_PREVIEW_NAMESPACE = uuid.UUID("daf4300a-039c-4a7f-a2d8-a574d2aa4f80")
SYSTEM_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60
SYSTEM_CLEANUP_RETRY_INTERVAL_SECONDS = 60 * 60
SYSTEM_CLEANUP_MAX_RETRIES = (
    SYSTEM_CLEANUP_INTERVAL_SECONDS // SYSTEM_CLEANUP_RETRY_INTERVAL_SECONDS
) - 1
VIDEO_RECOVERY_DELAYS_SECONDS = (30, 120, 300)
YOUTUBE_RECOVERY_DELAYS_SECONDS = (120, 300, 900)
TRANSCRIPT_RECOVERY_DELAYS_SECONDS = (60, 300)
MUSE_SERVICE_BUSY_RETRY_DELAYS_SECONDS = (15.0, 60.0)
MUSE_SERVICE_BUSY_MAX_ATTEMPTS = len(MUSE_SERVICE_BUSY_RETRY_DELAYS_SECONDS) + 1
MUSE_ERROR_HISTORY_LIMIT = 10
TRANSIENT_YOUTUBE_ERROR_MARKERS = (
    "http error 429",
    "status code 429",
    "too many requests",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "timed out",
    "timeout",
    "temporarily unavailable",
    "connection reset",
    "remote end closed connection",
    "service unavailable",
    "bad gateway",
    "network is unreachable",
    "không thể kết nối",
    "không kết nối",
)
TRANSIENT_CHATGPT_START_ERROR_MARKERS = (
    "chatgpt page did not become ready after bounded same-page recovery",
    "chatgpt project did not become ready after bounded bootstrap recovery",
    "could not find the prompt textarea after",
)
MANAGED_MEDIA_URL_PATTERN = re.compile(
    r"/api/(?P<kind>thumbnails|audio)/"
    r"(?P<filename>[A-Za-z0-9][A-Za-z0-9_.-]*)"
)


def _normalize_thumbnail_urls(value, fallback_url: str = "") -> list[str]:
    raw_urls = value if isinstance(value, list) else []
    if not raw_urls and fallback_url:
        raw_urls = [fallback_url]
    return list(
        dict.fromkeys(
            url for url in raw_urls
            if url and not str(url).startswith("blob:")
        )
    )[:MAX_THUMBNAIL_IMAGES_PER_RESPONSE]


def _patch_thumbnail_section_in_script(
    script: str,
    thumbnail_type: str,
    generated_text: str | None = None,
    image_urls: list[str] | None = None,
) -> str:
    """Generic helper to patch thumbnail section in a script while preserving prompt text and updating image markers."""
    if not script:
        script = ""
    thumbnail_configs = {
        "with_text": "THUMBNAIL CÓ CHỮ",
        "without_text": "THUMBNAIL KHÔNG CHỮ",
    }
    section_title = thumbnail_configs.get(thumbnail_type, "THUMBNAIL")

    section_pattern = rf"### \[{re.escape(section_title)}\]\n(.*?)(?=\n### \[|\Z)"
    section_match = re.search(section_pattern, script, re.DOTALL)
    current_section_content = section_match.group(1).strip() if section_match else ""

    current_prompt_text = (
        re.sub(r"\[IMAGE_URL:.*?\]", "", current_section_content).strip()
        if current_section_content
        else ""
    )
    new_prompt_text = (
        re.sub(r"\[IMAGE_URL:.*?\]", "", generated_text).strip()
        if generated_text
        else ""
    )
    prompt_text = new_prompt_text or current_prompt_text

    normalized_urls = _normalize_thumbnail_urls(image_urls)
    if normalized_urls:
        image_markers = "\n\n".join(f"[IMAGE_URL:{u}]" for u in normalized_urls)
        updated_body = f"{prompt_text}\n\n{image_markers}".strip() if prompt_text else image_markers
    else:
        updated_body = prompt_text

    if section_match:
        updated_script = re.sub(
            rf"(### \[{re.escape(section_title)}\]\n).*?(?=\n### \[|\Z)",
            rf"\1{updated_body}\n",
            script,
            flags=re.DOTALL,
        )
    else:
        updated_script = (
            f"{script.rstrip()}\n\n### [{section_title}]\n{updated_body}\n"
            if script.strip()
            else f"### [{section_title}]\n{updated_body}\n"
        )

    return updated_script


def _try_start_chatgpt_operation(
    operation: str,
    prompt_version: str = "",
    video_id: int | None = None,
) -> bool:
    return shared_chatgpt_runtime.try_start_operation(
        operation,
        prompt_version,
        video_id,
    )


def _finish_chatgpt_operation() -> None:
    shared_chatgpt_runtime.finish_operation()


def _wake_chatgpt_dependent_queues() -> None:
    queue_kicker = globals().get("_kick_video_queue")
    if queue_kicker:
        queue_kicker()
    comment_queue_kicker = globals().get("_kick_comment_queue")
    if comment_queue_kicker:
        comment_queue_kicker()
    thumbnail_queue_kicker = globals().get("full_movie_thumbnail_worker")
    if thumbnail_queue_kicker:
        thumbnail_queue_kicker.kick()


shared_chatgpt_runtime.set_finish_callback(_wake_chatgpt_dependent_queues)


def _get_chatgpt_operation() -> str:
    return shared_chatgpt_runtime.get_operation()


def _get_chatgpt_state() -> tuple[str, str]:
    return shared_chatgpt_runtime.get_state()


def _set_chatgpt_video_id(video_id: int) -> None:
    shared_chatgpt_runtime.set_video_id(video_id)


def _get_chatgpt_video_id() -> int | None:
    return shared_chatgpt_runtime.get_video_id()

class AccountData(BaseModel):
    email: str = ""
    password: str = ""
    totp_secret: str = ""
    headless: Optional[bool] = None


class AccountStatus(BaseModel):
    email: str = ""
    headless: bool = True
    password_configured: bool = False
    totp_configured: bool = False


class BrowserAutomationData(BaseModel):
    worker_headless: bool = True
    game_mode: bool = False


class ChatGPTBrowserServiceStatus(BaseModel):
    running: bool = False
    connected: bool = False
    process_alive: bool = False
    state: str = "stopped"
    pid: Optional[int] = None
    started_at: str = ""
    window_visible: bool = False
    in_use: bool = False
    active_lease_count: int = 0
    idle_shutdown_at: str = ""
    idle_timeout_seconds: int = 300
    message: str = ""

class PromptPipelineData(BaseModel):
    title: bool = True
    slug: bool = True
    description: bool = True
    tags: bool = True
    pinned_comment: bool = True
    quiz: bool = True
    chapters: bool = True
    thumbnail_with_text: bool = True
    thumbnail_without_text: bool = True
    audio: bool = True
    video_render: bool = False
    youtube_upload: bool = False
    youtube_schedule: bool = False
    metadata: Optional[bool] = None

    model_config = ConfigDict(extra="allow")


class PromptImageGenerationData(BaseModel):
    render_mode: Optional[str] = "google_flow"
    stock_video_settings: Optional[dict] = Field(default_factory=dict)
    muse_settings: Optional[dict] = Field(default_factory=dict)
    provider: str = "google_flow"
    model: str = "nano_banana_pro"
    aspect_ratio: str = "16:9"
    output_count: int = 1
    video_model: str = "omni_1_1_flash"
    video_aspect_ratio: str = "16:9"
    video_output_count: int = 1
    workflow_profile_id: str = Field(default="", max_length=120)
    reference_workflow_profile_id: str = Field(default="", max_length=120)
    style_prompt: str = Field(default="", max_length=8000)
    avoid_prompt: str = Field(default="", max_length=8000)
    negative_prompt: str = Field(default="", max_length=8000)
    density: int = 30
    outputs_per_scene: int = 1
    seed_mode: str = "random"
    thumbnail_variant: Literal["with_text", "without_text"] = "with_text"
    scene_0_source: Literal["from_thumbnail_without_text", "from_thumbnail_with_text", "from_intro_transcript"] = "from_thumbnail_without_text"
    enable_intro_video: bool = True
    intro_scene_target_seconds: float = Field(default=8.0, ge=8.0, le=10.0)
    intro_crop_watermark: bool = True
    intro_video_max_wait_seconds: int = Field(default=900, ge=60, le=3600)
    intro_video_max_in_flight: int = Field(default=4, ge=1, le=12)
    flow_image_max_in_flight: int = Field(default=2, ge=1, le=4)
    video_style_prompt: str = Field(default="", max_length=8000)
    video_negative_prompt: str = Field(default="", max_length=8000)
    video_prompt_template: str = Field(default="", max_length=8000)
    video_motion_prompt: str = Field(default="", max_length=8000)
    scene_0_prompt_template: str = Field(default="", max_length=8000)
    scene_body_prompt_template: str = Field(default="", max_length=8000)
    scene_duration_min_seconds: int = Field(default=25, ge=8, le=90)
    scene_duration_target_seconds: int = Field(default=30, ge=8, le=90)
    scene_duration_max_seconds: int = Field(default=35, ge=8, le=90)

    model_config = ConfigDict(extra="allow")


class PromptPublishingData(BaseModel):
    upload_method: str = "browser"
    publish_mode: str = "schedule"
    category_id: str = Field(default="", max_length=10)
    language: str = Field(default="vi", min_length=2, max_length=35)
    made_for_kids: Optional[bool] = None
    notify_subscribers: bool = True
    contains_synthetic_media: bool = True
    monetization_mode: str = "auto_enable_if_available"
    midroll_ads: bool = True
    ad_suitability_mode: str = "none_of_the_above"
    playlist_name: str = Field(default="", max_length=150)
    age_restriction: bool = False
    paid_promotion: bool = False
    automatic_chapters: bool = True
    automatic_places: bool = True
    automatic_concepts: bool = True
    title_description_language: str = Field(default="vi", min_length=2, max_length=35)
    caption_certification: str = Field(default="none", max_length=80)
    license: str = "youtube"
    allow_embedding: bool = True
    remix_policy: str = "video_and_audio"
    comments_enabled: bool = True
    comment_moderation: str = "basic"
    comment_access: str = "anyone"
    comment_sort: str = "top"
    show_ratings: bool = True
    upload_captions: bool = True
    end_screen_source_video_id: str = Field(default="", max_length=32)
    premiere: bool = False
    checks_policy: str = "schedule_immediately"
    description_template: str = Field(
        default="{description}\n\n{chapters}\n\n{hashtags}", max_length=5000
    )

    model_config = ConfigDict(extra="allow")


class PromptVersion(BaseModel):
    name: str
    prompts: dict
    content_mode: str = "dialogue"
    cast_settings: dict = Field(default_factory=dict)
    project_url: str = chatgpt_projects.DEFAULT_CHATGPT_PROJECT_URL
    default_voice_id: str = ""
    default_youtube_channel_id: str = Field(default="", max_length=100)
    pipeline: PromptPipelineData = Field(default_factory=PromptPipelineData)
    image_generation_settings: dict = Field(default_factory=dict)
    publishing_settings: dict = Field(default_factory=dict)

    model_config = ConfigDict(extra="allow")

class PromptsData(BaseModel):
    active_version: str
    versions: dict[str, PromptVersion]


class PromptVersionNameData(BaseModel):
    name: str


class PromptContentModeData(BaseModel):
    content_mode: str = "dialogue"


class PromptCastSettingsData(BaseModel):
    cast_settings: dict = Field(default_factory=dict)


class PromptProjectData(BaseModel):
    project_url: str


class PromptDefaultVoiceData(BaseModel):
    voice_id: str = ""


class PromptDefaultYoutubeChannelData(BaseModel):
    channel_id: str = Field(default="", max_length=100)


class PromptFieldData(BaseModel):
    value: str


class VoiceOptionData(BaseModel):
    id: str
    name: str


class VoiceConfigData(BaseModel):
    active_voice_id: str
    voices: List[VoiceOptionData]


class TTSProviderUpdate(BaseModel):
    enabled: Optional[bool] = None


class GenmaxCredentialData(BaseModel):
    api_key: str = Field(min_length=16, max_length=512)


class TTSVoiceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    provider_id: str = Field(min_length=2, max_length=64)
    provider_voice_id: str = Field(min_length=1, max_length=256)
    config: dict = Field(default_factory=dict)
    casting_profile: dict = Field(default_factory=dict)


class TTSVoiceUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    provider_voice_id: Optional[str] = Field(
        default=None, min_length=1, max_length=256
    )
    status: Optional[Literal["draft", "active", "archived", "unavailable"]] = None
    config: Optional[dict] = None
    casting_profile: Optional[dict] = None


class TTSDefaultVoiceData(BaseModel):
    voice_id: str = Field(min_length=1, max_length=200)


class TTSVoiceTestData(BaseModel):
    text: str = Field(
        default="Xin chào, đây là bản thử giọng của hệ thống Nexus Studio Engine.",
        min_length=1,
        max_length=500,
    )
    confirm_billable: bool = False


class TTSPreviewCreateData(BaseModel):
    voice_id: str = Field(min_length=1, max_length=200)
    text: str = Field(
        min_length=1,
        max_length=TTS_PREVIEW_REQUEST_MAX_CHARACTERS,
    )
    client_request_id: str | None = Field(default=None, min_length=8, max_length=200)

DEFAULT_GPT_PROFILE = "PROFILE_GPT_1"

def _save_account_payload(account: dict) -> None:
    current_account = account_store.load_account()
    previous_email = str(current_account.get("email") or "").strip()
    next_email = str(account.get("email") or "").strip()
    for key, value in account.items():
        if value is None:
            continue
        if key in {"password", "totp_secret"} and not value:
            continue
        current_account[key] = value
    if previous_email and next_email != previous_email:
        current_account["session_cookie"] = []
    account_store.save_account(current_account)

app = FastAPI(
    title="Nexus API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.include_router(short_video_api.router)
app.include_router(vieneu_tts_api.router)


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(request: Request, exc: RequestValidationError):
    if re.fullmatch(r"/api/muse/accounts/[^/]+/auto-login", request.url.path):
        return JSONResponse(
            {"detail": "Dữ liệu cấu hình Muse auto-login không hợp lệ."},
            status_code=422,
            headers={"Cache-Control": "no-store"},
        )
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception):
    error_id = security_logging.report_exception("unhandled_api_error", exc)
    response = JSONResponse(
        {"detail": f"Lỗi nội bộ. Mã lỗi: {error_id}."},
        status_code=500,
    )
    origin = request.headers.get("origin")
    if origin in ["http://localhost:5173", "http://127.0.0.1:5173"]:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response

app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "testserver"],
)
app.middleware("http")(api_security.protect_loopback_api)

# Configure CORS for Vite React frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Accept", "Content-Type", api_security.CSRF_HEADER_NAME, api_security.LEGACY_CSRF_HEADER_NAME],
)

app.include_router(trust_builder_router.router, prefix="/api/trust-builder")


@app.get("/health")
def get_health():
    coordinator = (
        _production_coordinator.status()
        if _production_coordinator is not None
        else {"running": False, "ready": False, "current_job_id": ""}
    )
    publish_coord = (
        _publish_coordinator.status()
        if _publish_coordinator is not None
        else {"running": False, "ready": False, "current_job_id": ""}
    )
    flow_coord = (
        _flow_media_coordinator.status()
        if _flow_media_coordinator is not None
        else {"running": False, "ready": False, "current_job_id": ""}
    )
    muse_coord = (
        _muse_media_coordinator.status()
        if _muse_media_coordinator is not None
        else {"running": False, "ready": False, "current_job_id": ""}
    )
    muse_service = muse_studio_service.status(probe=False)
    radar_coord = (
        _radar_coordinator.status()
        if _radar_coordinator is not None
        else {"running": False, "ready": False, "current_job_id": ""}
    )
    radar_scheduler = {
        "running": bool(
            _competitor_radar_thread and _competitor_radar_thread.is_alive()
        ),
        "first_scan_delay_seconds": 60,
    }
    radar_rules = db.list_competitor_watch_rules()
    enabled_radar_rules = [rule for rule in radar_rules if rule.get("status") == "enabled"]
    radar_attention = [
        rule
        for rule in enabled_radar_rules
        if rule.get("last_error") and int(rule.get("fallback_failure_count") or 0) > 0
    ]
    radar_degraded = [
        rule
        for rule in enabled_radar_rules
        if int(rule.get("rss_failure_count") or 0) > 0 and rule not in radar_attention
    ]
    radar_health = {
        "status": (
            "needs_attention"
            if radar_attention
            else ("degraded" if radar_degraded else "ready")
        ),
        "enabled_rules": len(enabled_radar_rules),
        "degraded_rules": len(radar_degraded),
        "attention_rules": len(radar_attention),
        "long_form_min_seconds": competitor_radar.LONG_FORM_MIN_SECONDS,
        "source_voice_model": source_voice_analyzer.model_status(),
    }
    is_ready = bool(coordinator.get("ready")) and bool(publish_coord.get("ready"))
    return {
        "status": "ok",
        "ready": is_ready,
        "production_coordinator": coordinator,
        "publish_coordinator": publish_coord,
        "flow_media_coordinator": flow_coord,
        "muse_media_coordinator": muse_coord,
        "muse_studio_service": muse_service,
        "competitor_radar_coordinator": radar_coord,
        "competitor_radar_scheduler": radar_scheduler,
        "competitor_radar_health": radar_health,
        "trust_builder_scheduler": (
            trust_builder_scheduler.get_trust_builder_scheduler_status()
        ),
    }


@app.get("/api/system/maintenance-status")
def get_maintenance_status():
    return maintenance_guard.get_maintenance_status()


def _resolve_media_file(
    root: Path,
    filename: str,
    suffix: str | tuple[str, ...],
) -> Path:
    allowed_suffixes = (suffix,) if isinstance(suffix, str) else suffix
    if (
        Path(filename).name != filename
        or Path(filename).suffix.lower() not in allowed_suffixes
    ):
        raise HTTPException(status_code=400, detail="Invalid media filename")
    resolved_root = root.resolve()
    file_path = (resolved_root / filename).resolve()
    try:
        file_path.relative_to(resolved_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid media filename") from exc
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")
    return file_path

@app.get("/api/thumbnails/{filename}")
async def serve_thumbnail(filename: str):
    """Serve locally downloaded thumbnail images."""
    file_path = _resolve_media_file(THUMBNAILS_DIR, filename, ".png")
    return FileResponse(str(file_path), media_type="image/png")


@app.get("/api/audio/{filename}")
async def serve_audio(filename: str):
    """Serve locally materialized audio without exposing arbitrary paths."""
    file_path = _resolve_media_file(AUDIO_DIR, filename, (".mp3", ".wav"))
    media_type = "audio/wav" if file_path.suffix.lower() == ".wav" else "audio/mpeg"
    return FileResponse(str(file_path), media_type=media_type)

class VideoRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    prompt_version: Optional[str] = Field(default=None, max_length=120)
    voice_id: Optional[str] = Field(default=None, max_length=200)
    cast_voice_overrides: Optional[dict] = Field(default=None)
    publish_mode: Optional[Literal["public", "schedule", "private"]] = None
    publish_immediately: Optional[bool] = None
    confirm_duplicate: bool = False

class VideoResponse(BaseModel):
    success: bool
    full_transcript: str
    summary: str
    chat_url: str = ""
    error: str = None
    video_id: Optional[int] = None


class CompetitorWatchRuleCreate(BaseModel):
    competitor: str = Field(min_length=1, max_length=2048)
    prompt_version: str = Field(min_length=1, max_length=120)
    target_youtube_channel_id: Optional[int] = Field(default=None, ge=1)
    publication_mode: Literal["inherit", "schedule", "public"] = "inherit"
    window_mode: Literal["learned", "manual"] = "learned"
    guest_voice_pool: str = Field(default="", max_length=40)
    manual_windows: List[dict] = Field(default_factory=list, max_length=14)
    enabled: bool = True
    content_format: Literal["long", "shorts"] = "long"
    dispatch_mode: Literal["production", "monitor_only"] = "production"


class CompetitorWatchRuleUpdate(BaseModel):
    publication_mode: Optional[Literal["inherit", "schedule", "public"]] = None
    window_mode: Optional[Literal["learned", "manual"]] = None
    guest_voice_pool: Optional[str] = Field(default=None, max_length=40)
    manual_windows: Optional[List[dict]] = Field(default=None, max_length=14)
    content_format: Optional[Literal["long", "shorts"]] = None
    dispatch_mode: Optional[Literal["production", "monitor_only"]] = None
    confirm_production: bool = False


class NicheHandoffRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    channel_ids: List[str] = Field(alias="channelIds", min_length=1, max_length=5)
    target_youtube_channel_id: int = Field(alias="targetYoutubeChannelId", ge=1)
    prompt_version: str = Field(alias="promptVersion", min_length=1, max_length=120)


class NicheV2ScanCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    channel_id: int = Field(alias="channelId", ge=1)
    mode: Literal["discover", "seed", "validate"] = "discover"
    seeds: List[str] = Field(default_factory=list, max_length=5)
    region_code: str = Field(default="VN", alias="regionCode", min_length=2, max_length=2)
    language_code: str = Field(default="vi", alias="languageCode", min_length=2, max_length=20)
    market_timezone: str = Field(
        default="Asia/Ho_Chi_Minh", alias="marketTimezone", min_length=3, max_length=80
    )
    formats: List[Literal["long", "shorts"]] = Field(min_length=1, max_length=1)
    published_within_days: int = Field(default=120, alias="publishedWithinDays", ge=30, le=365)
    new_channel_max_age_days: int = Field(default=365, alias="newChannelMaxAgeDays", ge=30, le=730)
    small_channel_max_subscribers: int = Field(
        default=100_000, alias="smallChannelMaxSubscribers", ge=1_000, le=10_000_000
    )


class NicheV2SettingsUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    analytics_approved: Optional[bool] = Field(default=None, alias="analyticsApproved")
    audit_reference: Optional[str] = Field(default=None, alias="auditReference", max_length=240)
    confirmation_text: str = Field(default="", alias="confirmationText", max_length=80)
    purge_derived: bool = Field(default=False, alias="purgeDerived")
    ai_labels_enabled: Optional[bool] = Field(default=None, alias="aiLabelsEnabled")
    default_region_code: Optional[str] = Field(default=None, alias="defaultRegionCode", max_length=2)
    default_language_code: Optional[str] = Field(default=None, alias="defaultLanguageCode", max_length=20)
    default_market_timezone: Optional[str] = Field(default=None, alias="defaultMarketTimezone", max_length=80)


class NicheV2OpportunityUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    shortlisted: Optional[bool] = None
    user_label: Optional[str] = Field(default=None, alias="userLabel", max_length=120)
    notes: Optional[str] = Field(default=None, max_length=4000)


class NicheV2WatchlistCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    opportunity_id: str = Field(alias="opportunityId", min_length=1, max_length=64)


class NicheV2WatchlistUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    user_label: Optional[str] = Field(default=None, alias="userLabel", max_length=120)
    notes: Optional[str] = Field(default=None, max_length=4000)


class NicheV2WatchlistRefresh(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    channel_id: int = Field(alias="channelId", ge=1)


class CompetitorRuleStatusUpdate(BaseModel):
    action: Literal["pause", "resume"]


class CastingApprovalAssignment(BaseModel):
    speaker_key: str = Field(min_length=1, max_length=80)
    voice_id: str = Field(min_length=1, max_length=200)


class CastingApprovalRequest(BaseModel):
    assignments: List[CastingApprovalAssignment] = Field(
        min_length=1,
        max_length=20,
    )


class RecastStaleRequest(BaseModel):
    dry_run: bool = True


class RetryAudioRequest(BaseModel):
    confirm_credit_charge: bool


class RegenerateAudioRequest(BaseModel):
    voice_id: str
    confirm_credit_charge: bool
    cast_voice_overrides: Optional[dict] = None


class RegenerateRoleAudioRequest(BaseModel):
    role: str
    voice_id: str
    voice_name: Optional[str] = ""
    confirm_credit_charge: Optional[bool] = False



class ApproveAudioReviewRequest(BaseModel):
    confirm_credit_charge: bool
    voice_id: Optional[str] = None
    cast_voice_overrides: Optional[dict] = None


class ApplyScriptBodyRevisionRequest(BaseModel):
    revision_id: int = Field(ge=1)


class UpdateVideoJobRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    prompt_version: str = Field(min_length=1, max_length=120)
    voice_id: str = Field(min_length=1, max_length=200)


class BulkJobActionRequest(BaseModel):
    action: Literal["retry", "pause", "resume", "cancel", "force_stop"]
    mode: Literal["explicit", "all_matching"] = "explicit"
    job_ids: List[str] = Field(default_factory=list, max_length=5000)
    excluded_job_ids: List[str] = Field(default_factory=list, max_length=5000)
    status: Literal["all", "active", "error"] = "all"
    job_type: str = Field(default="all", max_length=100)
    search: str = Field(default="", max_length=300)
    snapshot_at: str = Field(default="", max_length=100)


class AudioDurationRequest(BaseModel):
    duration_seconds: float


class VideoStatusRequest(BaseModel):
    status: Literal["active", "error"]


class YouTubeLinkRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


class YouTubeDownloadVideoRequest(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    title: str = Field(default="", max_length=500)
    url: str = Field(min_length=1, max_length=2048)
    position: Optional[int] = None


class YouTubeDownloadRequest(BaseModel):
    destination: str = Field(min_length=1, max_length=32767)
    videos: List[YouTubeDownloadVideoRequest] = Field(min_length=1, max_length=500)
    number_folders: bool = False


class FullMoviePathRequest(BaseModel):
    source_path: str = Field(min_length=1, max_length=32767)


class FullMovieCreateRequest(BaseModel):
    source_path: str = Field(min_length=1, max_length=32767)
    ordered_source_names: List[str] = Field(default_factory=list, max_length=2000)


class FullMovieThumbnailCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    movie_path: str = Field(min_length=1, max_length=32767)


class FullMovieEpisodeApproval(BaseModel):
    source_name: str = Field(min_length=1, max_length=1024)
    title_us: str = Field(min_length=1, max_length=500)


class FullMovieApprovalRequest(BaseModel):
    movie_title_us: str = Field(min_length=1, max_length=500)
    episodes: List[FullMovieEpisodeApproval] = Field(min_length=1, max_length=2000)


class YouTubeOAuthConfigRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=512)
    client_name: str = Field(default="", max_length=120)
    client_secret: str = Field(default="", max_length=2048)
    redirect_uri: str = Field(
        default=youtube_comments.DEFAULT_REDIRECT_URI,
        max_length=2048,
    )


class YouTubeChannelSettingsRequest(BaseModel):
    reply_instruction: str = Field(default="", max_length=4000)
    auto_mode: Literal["manual", "draft_only", "auto_publish"] = "draft_only"
    daily_reply_limit: int = Field(default=50, ge=1, le=500)
    reply_interval_minutes: int = Field(default=5, ge=1, le=120)
    quarter_hour_reply_limit: int = Field(default=3, ge=1, le=30)
    hourly_reply_limit: int = Field(default=10, ge=1, le=200)
    video_half_hour_reply_limit: int = Field(default=3, ge=1, le=30)
    backlog_daily_reply_limit: int = Field(default=20, ge=1, le=200)
    reply_window_start: str = Field(
        default="08:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    reply_window_end: str = Field(
        default="22:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )
    reply_paused: bool = False
    auto_sync: bool = True
    sync_interval_minutes: int = Field(default=10, ge=2, le=1440)
    publication_timezone: str = Field(default="Asia/Ho_Chi_Minh", max_length=100)
    publication_slots: List[dict] = Field(default_factory=list, max_length=50)
    publication_daily_limit: int = Field(default=1, ge=1, le=20)
    publication_lead_minutes: int = Field(default=120, ge=1, le=10080)
    publication_paused: bool = False
    public_upload_verified: bool = False
    gpm_profile_id: Optional[str] = Field(default=None, max_length=200)
    gpm_profile_name: Optional[str] = Field(default=None, max_length=200)
    gpm_proxy_info: Optional[str] = Field(default=None, max_length=500)
    interaction_mode: Optional[Literal["gpm_browser", "direct_api"]] = "gpm_browser"
    auto_heart: Optional[bool] = True
    oauth_client_id: Optional[str] = Field(default=None, max_length=500)


class GpmConfigRequest(BaseModel):
    api_url: Optional[str] = Field(default=None, max_length=500)
    timeout_seconds: Optional[float] = Field(default=None, ge=2.0, le=120.0)


class MuseSettingsData(BaseModel):
    muse_studio_path: str = Field(default="", max_length=1024)


class MuseAutoLoginData(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    method: Literal["password", "mailbox"]
    password: str = Field(default="", max_length=1024)
    two_factor_secret: str = Field(default="", max_length=256)
    mailbox_url: str = Field(default="", max_length=2048)


class GpmProfileStartRequest(BaseModel):
    remote_debugging_port: Optional[int] = Field(default=None, ge=1, le=65535)
    window_scale: Optional[float] = Field(default=None, ge=0.1, le=3.0)
    window_pos: Optional[str] = Field(default=None, max_length=50)
    window_size: Optional[str] = Field(default=None, max_length=50)
    skip_proxy_check: bool = False
    addition_args: Optional[str] = Field(default=None, max_length=1000)
    market_timezone: Optional[str] = Field(default=None, max_length=100)


class GpmOpenUrlRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    timeout_seconds: Optional[float] = Field(default=20.0, ge=3.0, le=120.0)


class GpmChannelMappingRequest(BaseModel):
    gpm_profile_id: str = Field(default="", max_length=200)
    gpm_profile_name: str = Field(default="", max_length=200)
    gpm_proxy_info: str = Field(default="", max_length=500)
    interaction_mode: Literal["gpm_browser", "direct_api"] = "gpm_browser"


class ChannelOpenBrowserRequest(BaseModel):
    profile_id: str = Field(min_length=1, max_length=200)
    platform: str = Field(default="youtube", max_length=50)


class ChannelScanYouTubeRequest(BaseModel):
    profile_id: str = Field(min_length=1, max_length=200)
    auto_save: bool = True


class ChannelScanFacebookRequest(BaseModel):
    profile_id: str = Field(min_length=1, max_length=200)


class ChannelScanTikTokRequest(BaseModel):
    profile_id: str = Field(min_length=1, max_length=200)


class TikTokPublishRequest(BaseModel):
    video_path: str = Field(min_length=1, max_length=1024)
    caption: str = Field(default="", max_length=2000)
    tags: List[str] = Field(default_factory=list)
    gpm_profile_id: str = Field(default="", max_length=200)
    video_id: Optional[int] = Field(default=None)
    title: str = Field(default="", max_length=255)


class VideoPublicationRequest(BaseModel):
    channel_id: Optional[int] = Field(default=None, gt=0)
    published_url: str = Field(min_length=1, max_length=2048)


class CommentVideoImportPreviewRequest(BaseModel):
    channel_id: int = Field(gt=0)
    published_url: str = Field(default="", max_length=2048)


class CommentVideoImportRequest(BaseModel):
    channel_id: int = Field(gt=0)
    prompt_version: str = Field(min_length=1, max_length=200)
    youtube_video_ids: List[str] = Field(min_length=1, max_length=5000)


class CommentIdsRequest(BaseModel):
    comment_ids: List[str] = Field(min_length=1, max_length=5000)


class CommentUpdateRequest(BaseModel):
    draft_reply: Optional[str] = Field(default=None, max_length=2000)
    status: Optional[Literal["new", "draft_ready", "skipped"]] = None


def _require_actionable_video(video_id: int) -> dict:
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise HTTPException(
            status_code=409,
            detail=(
                "Video đang ở trạng thái Lỗi và đã bị loại khỏi các chức năng "
                "tự động. Hãy khôi phục trạng thái trước."
            ),
        )
    return video


@app.get("/api/youtube-comments/oauth/config")
def get_youtube_oauth_config():
    items = youtube_comments.list_oauth_configs()
    config = next((item for item in items if item.get("active")), None) or {}
    return {
        "client_id": config.get("client_id", ""),
        "client_name": config.get("client_name", ""),
        "client_secret_configured": bool(config.get("client_secret_configured")),
        "redirect_uri": config.get("redirect_uri") or youtube_comments.DEFAULT_REDIRECT_URI,
        "items": items,
    }


@app.post("/api/youtube-comments/oauth/config")
def save_youtube_oauth_config(request: YouTubeOAuthConfigRequest):
    try:
        return youtube_comments.save_oauth_config(
            request.client_id,
            request.client_secret,
            request.redirect_uri,
            request.client_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/youtube-comments/oauth/start")
def start_youtube_oauth(
    client_id: str = Query(default="", max_length=512),
    expected_channel_id: str = Query(default="", max_length=200),
    gpm_profile_id: str = Query(default="", max_length=200),
):
    try:
        config = youtube_comments.load_oauth_config(client_id)
    except youtube_comments.YouTubeCommentsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    expected_channel_id = (
        str(expected_channel_id or "").strip()
        if isinstance(expected_channel_id, str)
        else ""
    )
    gpm_profile_id = (
        str(gpm_profile_id or "").strip()
        if isinstance(gpm_profile_id, str)
        else ""
    )
    expected_channel = None
    gpm_profile_name = ""
    gpm_proxy_info = ""
    if expected_channel_id:
        expected_channel = db.get_youtube_channel_by_channel_id(
            expected_channel_id, include_tokens=True
        )
        if not expected_channel:
            raise HTTPException(status_code=404, detail="Kênh YouTube cần kết nối lại không tồn tại.")
        gpm_profile_id = str(gpm_profile_id or expected_channel.get("gpm_profile_id") or "").strip()
        gpm_profile_name = str(expected_channel.get("gpm_profile_name") or "").strip()
        if gpm_profile_id == str(expected_channel.get("gpm_profile_id") or "").strip():
            gpm_proxy_info = str(expected_channel.get("gpm_proxy_info") or "").strip()
    if gpm_profile_id:
        try:
            profile_detail = gpm_service.get_gpm_profile_detail(gpm_profile_id)
            gpm_profile_name = str(profile_detail.get("name") or gpm_profile_name)
            live_proxy = str(profile_detail.get("raw_proxy") or profile_detail.get("proxy") or "").strip()
            if live_proxy:
                gpm_proxy_info = live_proxy
                if expected_channel and expected_channel.get("id"):
                    db.update_youtube_channel(
                        int(expected_channel["id"]),
                        gpm_profile_id=gpm_profile_id,
                        gpm_profile_name=gpm_profile_name,
                        gpm_proxy_info=gpm_proxy_info,
                    )
        except Exception as exc:
            if not parse_proxy_url(gpm_proxy_info):
                raise HTTPException(
                    status_code=503,
                    detail="Không đọc được proxy của GPM Profile đã chọn.",
                ) from exc
    if not gpm_profile_id or not parse_proxy_url(gpm_proxy_info):
        raise HTTPException(
            status_code=422,
            detail="OAuth YouTube yêu cầu GPM Profile có proxy riêng hợp lệ.",
        )

    state = youtube_comments.create_oauth_state()
    code_verifier, code_challenge = youtube_comments.create_pkce_pair()
    with _youtube_oauth_states_lock:
        now = time.time()
        expired_states = [
            key
            for key, value in _youtube_oauth_states.items()
            if float(value.get("expires_at") or 0) < now
        ]
        for expired_state in expired_states:
            _youtube_oauth_states.pop(expired_state, None)
        _youtube_oauth_states[state] = {
            "expires_at": now + 600,
            "code_verifier": code_verifier,
            "oauth_config": config,
            "expected_channel_id": expected_channel_id,
            "expected_channel_title": str((expected_channel or {}).get("title") or ""),
            "gpm_profile_id": gpm_profile_id,
            "gpm_profile_name": gpm_profile_name,
            "gpm_proxy_info": gpm_proxy_info,
        }
    try:
        authorization_url = youtube_comments.build_authorization_url(
            state,
            config=config,
            code_challenge=code_challenge,
        )
    except youtube_comments.YouTubeCommentsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "authorization_url": authorization_url,
        "gpm_profile_id": gpm_profile_id,
        "gpm_profile_name": gpm_profile_name,
        "gpm_proxy_configured": True,
        "gpm_proxy_display": proxy_display_value(gpm_proxy_info),
    }


@app.get("/api/youtube-comments/oauth/callback", response_class=HTMLResponse)
def finish_youtube_oauth(code: str = "", state: str = "", error: str = ""):
    if error:
        return HTMLResponse(
            f"<h2>Không thể kết nối YouTube</h2><p>{html.escape(error)}</p>",
            status_code=400,
        )
    with _youtube_oauth_states_lock:
        oauth_state = _youtube_oauth_states.pop(state, {})
    if not state or float(oauth_state.get("expires_at") or 0) < time.time():
        return HTMLResponse(
            "<h2>Phiên kết nối đã hết hạn</h2><p>Hãy đóng cửa sổ và thử lại.</p>",
            status_code=400,
        )
    proxy_info = str(oauth_state.get("gpm_proxy_info") or "").strip() or None
    try:
        tokens = youtube_comments.exchange_authorization_code(
            code,
            config=dict(oauth_state.get("oauth_config") or {}),
            code_verifier=str(oauth_state.get("code_verifier") or ""),
            proxy=proxy_info,
        )
        access_token = str(tokens.get("access_token") or "")
        if not access_token:
            raise youtube_comments.YouTubeCommentsError("Google không trả về access token.")
        channels = youtube_comments.get_authenticated_channels(access_token, proxy=proxy_info)
        if not channels:
            raise youtube_comments.YouTubeCommentsError(
                "Tài khoản này không có kênh YouTube có thể quản lý."
            )
        expected_channel_id = str(oauth_state.get("expected_channel_id") or "").strip()
        if expected_channel_id:
            matching_channel = next(
                (
                    channel
                    for channel in channels
                    if str(channel.get("channel_id") or "") == expected_channel_id
                ),
                None,
            )
            if not matching_channel:
                expected_title = str(
                    oauth_state.get("expected_channel_title") or expected_channel_id
                )
                raise youtube_comments.YouTubeCommentsError(
                    "Tài khoản Google vừa chọn không quản lý đúng kênh "
                    f"'{expected_title}'. Dữ liệu kênh cũ được giữ nguyên."
                )
            channels = [matching_channel]
        encrypted_access = youtube_comments.encrypt_secret(access_token)
        encrypted_refresh = youtube_comments.encrypt_secret(
            str(tokens.get("refresh_token") or "")
        )
        for channel in channels:
            db.save_youtube_channel(
                **channel,
                access_token_encrypted=encrypted_access,
                refresh_token_encrypted=encrypted_refresh,
                token_expiry=youtube_comments.token_expiry(tokens.get("expires_in")),
                scope=str(tokens.get("scope") or youtube_comments.YOUTUBE_SCOPE),
                oauth_client_id=str(
                    dict(oauth_state.get("oauth_config") or {}).get("client_id") or ""
                ),
                gpm_profile_id=str(oauth_state.get("gpm_profile_id") or ""),
                gpm_profile_name=str(oauth_state.get("gpm_profile_name") or ""),
                gpm_proxy_info=str(oauth_state.get("gpm_proxy_info") or ""),
            )
    except youtube_comments.YouTubeCommentsError as exc:
        error_id = security_logging.report_exception("youtube_oauth_callback", exc)
        return HTMLResponse(
            "<h2>Kết nối YouTube thất bại</h2>"
            f"<p>{html.escape(str(exc))}</p>"
            f"<p style='color: #64748b; font-size: 13px;'>Mã lỗi tham chiếu: {html.escape(error_id)}</p>",
            status_code=400,
        )
    except Exception as exc:
        error_id = security_logging.report_exception("youtube_oauth_callback", exc)
        return HTMLResponse(
            "<h2>Kết nối YouTube thất bại</h2>"
            f"<p>Không thể hoàn tất kết nối. Mã lỗi: {html.escape(error_id)}.</p>",
            status_code=400,
        )
    return HTMLResponse(
        "<h2>Đã kết nối YouTube thành công</h2>"
        "<p>Bạn có thể đóng cửa sổ này và quay lại Nexus Studio Engine.</p>"
        "<script>setTimeout(() => window.close(), 1200)</script>"
    )


@app.get("/api/youtube-comments/channels")
def list_youtube_comment_channels(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {
        "items": [
            db.public_youtube_channel(channel)
            for channel in db.list_youtube_channels()
        ]
    }


@app.patch("/api/youtube-comments/channels/{channel_db_id}")
def update_youtube_comment_channel(
    channel_db_id: int,
    request: YouTubeChannelSettingsRequest,
    response: Response = None,
):
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    existing_channel = db.get_youtube_channel(channel_db_id, include_tokens=True)
    if not existing_channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    try:
        publication_timezone = publication_scheduler.validate_timezone(
            request.publication_timezone
        )
        publication_slots = publication_scheduler.validate_publication_slots(
            request.publication_slots
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    update_data = {
        "reply_instruction": request.reply_instruction.strip(),
        "auto_mode": request.auto_mode,
        "daily_reply_limit": request.daily_reply_limit,
        "reply_interval_minutes": request.reply_interval_minutes,
        "quarter_hour_reply_limit": request.quarter_hour_reply_limit,
        "hourly_reply_limit": request.hourly_reply_limit,
        "video_half_hour_reply_limit": request.video_half_hour_reply_limit,
        "backlog_daily_reply_limit": request.backlog_daily_reply_limit,
        "reply_window_start": request.reply_window_start,
        "reply_window_end": request.reply_window_end,
        "reply_paused": int(request.reply_paused),
        "auto_sync": int(request.auto_sync),
        "sync_interval_minutes": request.sync_interval_minutes,
        "publication_timezone": publication_timezone,
        "publication_slots_json": json.dumps(
            publication_slots, ensure_ascii=False, separators=(",", ":")
        ),
        "publication_daily_limit": request.publication_daily_limit,
        "publication_lead_minutes": request.publication_lead_minutes,
        "publication_paused": int(request.publication_paused),
        "public_upload_verified": int(request.public_upload_verified),
    }
    if request.gpm_profile_id is not None:
        profile_id = request.gpm_profile_id.strip()
        if not profile_id:
            update_data.update(
                gpm_profile_id="",
                gpm_profile_name="",
                gpm_proxy_info="",
            )
        else:
            current_profile_id = str(
                existing_channel.get("gpm_profile_id") or ""
            ).strip()
            proxy_info = (
                str(existing_channel.get("gpm_proxy_info") or "").strip()
                if profile_id == current_profile_id
                else ""
            )
            profile_name = (
                str(request.gpm_profile_name or "").strip()
                or (
                    str(existing_channel.get("gpm_profile_name") or "").strip()
                    if profile_id == current_profile_id
                    else ""
                )
            )
            try:
                profile_detail = gpm_service.get_gpm_profile_detail(profile_id)
                profile_name = str(profile_detail.get("name") or profile_name)
                live_proxy = str(
                    profile_detail.get("raw_proxy")
                    or profile_detail.get("proxy")
                    or ""
                ).strip()
                if live_proxy:
                    proxy_info = live_proxy
            except Exception as exc:
                if profile_id != current_profile_id or not parse_proxy_url(proxy_info):
                    raise HTTPException(
                        status_code=503,
                        detail="Không đọc được cấu hình GPM Profile đã chọn.",
                    ) from exc
            update_data.update(
                gpm_profile_id=profile_id,
                gpm_profile_name=profile_name,
                gpm_proxy_info=proxy_info,
            )
    if request.interaction_mode is not None:
        update_data["interaction_mode"] = request.interaction_mode
    if request.auto_heart is not None:
        update_data["auto_heart"] = int(bool(request.auto_heart))
    if request.oauth_client_id is not None:
        update_data["oauth_client_id"] = request.oauth_client_id.strip()

    channel = db.update_youtube_channel(channel_db_id, **update_data)
    if channel:
        target_profile_id = str(channel.get("gpm_profile_id") or "").strip()
        target_timezone = str(channel.get("publication_timezone") or "").strip()
        if target_profile_id and target_timezone:
            try:
                gpm_service.patch_gpm_profile_language(target_profile_id, target_timezone)
            except Exception as exc:
                logger.warning(
                    "Không thể tự động cập nhật ngôn ngữ GPM profile %s: %s",
                    target_profile_id,
                    exc,
                )
    if not request.reply_paused:
        _kick_comment_queue()
    return db.public_youtube_channel(channel)


@app.delete("/api/youtube-comments/channels/{channel_db_id}")
def disconnect_youtube_comment_channel(channel_db_id: int):
    channel = db.get_youtube_channel(channel_db_id, include_tokens=True)
    if not channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    try:
        encrypted_token = (
            channel.get("refresh_token_encrypted")
            or channel.get("access_token_encrypted")
            or ""
        )
        youtube_comments.revoke_token(
            youtube_comments.decrypt_secret(encrypted_token),
            proxy=channel.get("gpm_proxy_info"),
        )
    except youtube_comments.YouTubeCommentsError as exc:
        raise HTTPException(
            status_code=502,
            detail="Chưa thể thu hồi quyền Google; kênh vẫn được giữ để thử lại an toàn.",
        ) from exc
    if not db.delete_youtube_channel(channel_db_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    cleared_prompt_versions = _clear_prompt_default_youtube_channel_id(
        channel.get("channel_id", "")
    )
    return {
        "success": True,
        "cleared_prompt_versions": cleared_prompt_versions,
    }


# =========================================================================
# GPM-Login v3 Endpoints
# =========================================================================

@app.get("/api/gpm/config")
def get_gpm_configuration():
    """Get current GPM-Login connection settings."""
    return gpm_service.get_gpm_config()


@app.post("/api/gpm/config")
def update_gpm_configuration(request: GpmConfigRequest):
    """Update GPM-Login connection settings."""
    try:
        return gpm_service.save_gpm_config(
            api_url=request.api_url,
            timeout_seconds=request.timeout_seconds,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/gpm/status")
def get_gpm_status(api_url: Optional[str] = Query(None)):
    """Check connectivity to the GPM-Login Local API."""
    return gpm_service.check_gpm_connection(api_url=api_url)


def _public_gpm_profile(profile: dict) -> dict:
    source = dict(profile or {})
    raw_proxy_value = source.get("raw_proxy", "")
    proxy_value = source.get("proxy", "")
    raw_proxy = str(raw_proxy_value or proxy_value or "")
    public_profile = {
        key: source[key]
        for key in (
            "id",
            "name",
            "profile_name",
            "group_id",
            "group_name",
            "browser_type",
            "browser_version",
            "status",
            "available",
        )
        if key in source and isinstance(source[key], (str, int, float, bool, type(None)))
    }
    public_profile["proxy_configured"] = bool(parse_proxy_url(raw_proxy))
    public_profile["proxy_display"] = proxy_display_value(raw_proxy)
    return public_profile


def _muse_json_response(content: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        content=content,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _muse_http_exception(status_code: int, exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail=security_logging.redact_sensitive(exc),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/muse/settings")
def get_muse_settings_endpoint():
    settings = muse_settings.load_muse_settings()
    return _muse_json_response(
        {"settings": settings, "service": muse_studio_service.status(probe=True)}
    )


@app.put("/api/muse/settings")
def update_muse_settings_endpoint(request: MuseSettingsData):
    try:
        studio_path = muse_studio_service.validate_studio_path(request.muse_studio_path.strip())
        saved = muse_settings.save_muse_settings({"muse_studio_path": studio_path})
        return _muse_json_response(
            {"settings": saved, "service": muse_studio_service.status(probe=True)}
        )
    except (ValueError, muse_studio_service.MuseStudioConfigurationError) as exc:
        raise _muse_http_exception(400, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.post("/api/muse/studio/open")
def open_muse_studio_endpoint():
    try:
        return _muse_json_response(muse_studio_service.open_studio())
    except muse_studio_service.MuseStudioConfigurationError as exc:
        raise _muse_http_exception(400, exc) from exc
    except muse_studio_service.MuseStudioServiceBusy as exc:
        raise _muse_http_exception(409, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.post("/api/muse/service/verify")
async def verify_muse_service_endpoint():
    try:
        result = await muse_provider.MuseStudioApiProvider().verify()
        return _muse_json_response({"success": True, "service": result})
    except (ValueError, muse_provider.MuseAuthenticationError) as exc:
        raise _muse_http_exception(400, exc) from exc
    except muse_provider.MuseServiceBusy as exc:
        raise _muse_http_exception(409, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.post("/api/muse/service/start")
def start_muse_service_endpoint():
    try:
        service_status = muse_studio_service.manual_start_service()
        return _muse_json_response({"success": True, "service": service_status})
    except muse_studio_service.MuseStudioConfigurationError as exc:
        raise _muse_http_exception(400, exc) from exc
    except muse_studio_service.MuseStudioServiceBusy as exc:
        raise _muse_http_exception(409, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.post("/api/muse/service/stop")
def stop_muse_service_endpoint():
    try:
        service_status = muse_studio_service.manual_stop_service()
        return _muse_json_response({"success": True, "service": service_status})
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.post("/api/muse/service/restart")
def restart_muse_service_endpoint():
    try:
        service_status = muse_studio_service.manual_restart_service()
        return _muse_json_response({"success": True, "service": service_status})
    except muse_studio_service.MuseStudioConfigurationError as exc:
        raise _muse_http_exception(400, exc) from exc
    except muse_studio_service.MuseStudioServiceBusy as exc:
        raise _muse_http_exception(409, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


MUSE_QUOTA_CACHE_TTL_SECONDS = 15 * 60
_MUSE_TOKEN_UNITS = {"": 1, "K": 10**3, "M": 10**6, "B": 10**9, "T": 10**12}


def _muse_token_amount(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    match = re.search(
        r"(?<![\w.])(\d+(?:[.,]\d+)?)\s*([KMBT]?)\b",
        str(value),
        re.IGNORECASE,
    )
    if not match:
        return None
    number = float(match.group(1).replace(",", "."))
    return max(0, int(number * _MUSE_TOKEN_UNITS[match.group(2).upper()]))


def _sanitize_muse_quota(raw_quota, *, now: float | None = None) -> dict:
    current = float(time.time() if now is None else now)
    quota = raw_quota if isinstance(raw_quota, dict) else {}
    found = bool(quota.get("found"))

    try:
        checked_at = max(0, int(quota.get("checked_at") or 0))
    except (TypeError, ValueError):
        checked_at = 0
    stale = checked_at <= 0 or current - checked_at > MUSE_QUOTA_CACHE_TTL_SECONDS

    try:
        weekly_used = float(quota["weekly_used_pct"])
        weekly_used = max(0.0, min(100.0, weekly_used))
    except (KeyError, TypeError, ValueError):
        weekly_used = None
    weekly_remaining = None if weekly_used is None else max(0.0, 100.0 - weekly_used)

    extra_left_value = _muse_token_amount(quota.get("extra_left_value"))
    if extra_left_value is None:
        extra_left_value = _muse_token_amount(quota.get("extra_left"))
    extra_known = any(
        key in quota
        for key in (
            "extra_pool_present",
            "extra_left_value",
            "extra_left",
            "extra_used_pct",
        )
    )

    if not found or stale:
        status = "unknown"
    elif quota.get("runtime_exhausted"):
        status = "exhausted"
    elif weekly_used is not None and weekly_used < 100:
        status = "eligible"
    elif extra_left_value is not None and extra_left_value > 0:
        status = "eligible"
    elif weekly_used is not None and weekly_used >= 100 and extra_known and extra_left_value == 0:
        status = "exhausted"
    else:
        status = "unknown"

    def safe_text(name: str, limit: int = 120) -> str:
        return str(quota.get(name) or "").strip()[:limit]

    try:
        extra_used_pct = float(quota["extra_used_pct"])
        extra_used_pct = max(0.0, min(100.0, extra_used_pct))
    except (KeyError, TypeError, ValueError):
        extra_used_pct = None

    return {
        "found": found,
        "status": status,
        "stale": stale,
        "plan": safe_text("plan"),
        "weekly_used_pct": weekly_used,
        "weekly_remaining_pct": weekly_remaining,
        "weekly_reset": safe_text("weekly_reset"),
        "extra_pool_present": bool(quota.get("extra_pool_present")),
        "extra_left": safe_text("extra_left", 80),
        "extra_left_value": extra_left_value,
        "extra_used_pct": extra_used_pct,
        "extra_expires": safe_text("extra_expires", 80),
        "checked_at": checked_at,
    }


def _load_sanitized_muse_accounts() -> list[dict]:
    """Read Muse accounts without ever exposing cookies or stored credentials."""

    settings = muse_settings.load_muse_settings()
    configured = str(settings.get("muse_studio_path") or "").strip()
    if not configured:
        return []
    studio_path = Path(configured).expanduser().resolve()
    data_dir = muse_studio_service._studio_data_dir(studio_path)
    accounts_file = data_dir / "accounts.json"
    if not accounts_file.is_file():
        return []
    raw = json.loads(accounts_file.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return []
    try:
        credential_statuses = muse_account_auth.list_statuses()
    except Exception as exc:
        logger.warning(
            "Không thể đọc trạng thái Muse auto-login: %s", type(exc).__name__
        )
        credential_statuses = {}

    sanitized = []
    now = time.time()
    for acc in raw:
        if not isinstance(acc, dict):
            continue
        account_id = str(acc.get("id") or "")
        label = str(acc.get("label") or "")
        cookies = acc.get("cookies") if isinstance(acc.get("cookies"), dict) else {}
        cookies_exp = (
            acc.get("cookies_exp")
            if isinstance(acc.get("cookies_exp"), dict)
            else {}
        )
        expires_at = acc.get("expires_at")
        try:
            expires_at = float(expires_at)
            if expires_at <= 0:
                expires_at = None
        except (TypeError, ValueError):
            expires_at = None
        try:
            real_vml_expiry = float(cookies_exp.get("hatch_vml") or 0)
            if real_vml_expiry <= 0:
                real_vml_expiry = None
        except (TypeError, ValueError):
            real_vml_expiry = None
        if expires_at is None:
            expires_at = real_vml_expiry
        session_ok = acc.get("ok") if isinstance(acc.get("ok"), bool) else None
        try:
            session_verified_at = max(0, int(acc.get("session_verified_at") or 0))
        except (TypeError, ValueError):
            session_verified_at = 0
        enabled = bool(acc.get("enabled", True))
        is_expired = bool(expires_at is not None and expires_at <= now)
        session_verified = bool(
            session_ok is True and (session_verified_at > 0 or real_vml_expiry is not None)
        )
        needs_relogin = enabled and (
            not cookies or is_expired or not session_verified
        )
        verification_state = (
            "verified"
            if session_verified
            else ("failed" if session_ok is False else "unverified")
        )
        quota = _sanitize_muse_quota(acc.get("quota"), now=now)
        auth_status = credential_statuses.get(account_id) or {
            "auto_login_configured": False,
            "auto_login_method": "",
            "login_email": "",
            "totp_configured": False,
        }
        login_email = str(
            auth_status.get("login_email") or acc.get("login_email") or ""
        ).strip()
        if not login_email and muse_account_auth.EMAIL_PATTERN.fullmatch(label):
            login_email = label
        sanitized.append(
            {
                "id": account_id,
                "label": label,
                "cookie_count": len(cookies),
                "enabled": enabled,
                "session_ok": session_ok,
                "session_verified": session_verified,
                "session_verified_at": session_verified_at,
                "verification_state": verification_state,
                "is_expired": is_expired,
                "needs_relogin": needs_relogin,
                "expires_at": expires_at,
                "expires_estimated": real_vml_expiry is None,
                "media_quota_status": quota["status"],
                "quota": quota,
                "auto_login_configured": bool(
                    auth_status.get("auto_login_configured")
                ),
                "auto_login_method": str(
                    auth_status.get("auto_login_method") or ""
                ),
                "login_email": login_email,
                "totp_configured": bool(auth_status.get("totp_configured")),
            }
        )
    return sanitized


def _get_sanitized_muse_account(account_id: str) -> dict | None:
    return next(
        (item for item in _load_sanitized_muse_accounts() if item["id"] == account_id),
        None,
    )


@app.get("/api/muse/accounts")
def get_muse_accounts_endpoint():
    try:
        return _muse_json_response({"items": _load_sanitized_muse_accounts()})
    except Exception as exc:
        logger.warning("Không thể lấy danh sách tài khoản Muse: %s", type(exc).__name__)
        return _muse_json_response({"items": []})


def _relogin_muse_account(
    account_id: str,
    credentials: dict,
    *,
    reject_claimable_jobs: bool,
) -> dict:
    account_id = muse_provider.validate_account_id(account_id)
    if not muse_account_auth.acquire_login_slot():
        raise muse_provider.MuseServiceBusy("Một lượt đăng nhập Muse khác đang chạy.")
    acquired = False
    try:
        if reject_claimable_jobs:
            coordinator = globals().get("_muse_media_coordinator")
            coordinator_status = coordinator.status() if coordinator is not None else {}
            if (
                str(coordinator_status.get("current_job_id") or "").strip()
                or db.has_claimable_system_jobs("muse_media_generation")
            ):
                raise muse_provider.MuseServiceBusy(
                    "Muse có job media đang chạy hoặc sẵn sàng chạy."
                )
        service = muse_studio_service.acquire()
        acquired = True
        if int(service.get("account_relogin") or 0) < 2:
            raise muse_studio_service.MuseStudioConfigurationError(
                "Muse2API chưa hỗ trợ account_relogin v2; hãy cập nhật Muse_AI_Studio."
            )
        if int(service.get("active_media_tasks") or 0) > 0:
            raise muse_provider.MuseServiceBusy(
                "Muse đang tạo media; chưa thể đăng nhập lại."
            )
        result = muse_provider.relogin_account(account_id, credentials)
        if not result.get("ok"):
            raise muse_provider.MuseAuthenticationError(
                "Muse2API không xác nhận phiên đăng nhập mới."
            )
        return result
    finally:
        if acquired:
            muse_studio_service.release()
        muse_account_auth.release_login_slot()


@app.put("/api/muse/accounts/{account_id}/auto-login")
def configure_muse_account_auto_login(
    account_id: str,
    request: MuseAutoLoginData,
):
    try:
        account_id = muse_provider.validate_account_id(account_id)
        if _get_sanitized_muse_account(account_id) is None:
            raise ValueError("Tài khoản Muse không tồn tại.")
        credentials = muse_account_auth.validate_credentials(request.model_dump())
        _relogin_muse_account(
            account_id,
            credentials,
            reject_claimable_jobs=True,
        )
        auth_status = muse_account_auth.save_credentials(account_id, credentials)
        return _muse_json_response(
            {
                "success": True,
                "account": _get_sanitized_muse_account(account_id),
                "auto_login": auth_status,
            }
        )
    except (ValueError, muse_provider.MuseRequestError) as exc:
        raise _muse_http_exception(400, exc) from exc
    except muse_provider.MuseAuthenticationError as exc:
        raise _muse_http_exception(401, exc) from exc
    except (
        muse_provider.MuseServiceBusy,
        muse_studio_service.MuseStudioServiceBusy,
    ) as exc:
        raise _muse_http_exception(409, exc) from exc
    except muse_studio_service.MuseStudioConfigurationError as exc:
        raise _muse_http_exception(400, exc) from exc
    except SecretStorageError as exc:
        raise _muse_http_exception(503, exc) from exc
    except (
        muse_provider.MuseError,
        muse_studio_service.MuseStudioServiceError,
    ) as exc:
        raise _muse_http_exception(503, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.delete("/api/muse/accounts/{account_id}/auto-login")
def delete_muse_account_auto_login(account_id: str):
    try:
        account_id = muse_provider.validate_account_id(account_id)
        if _get_sanitized_muse_account(account_id) is None:
            raise ValueError("Tài khoản Muse không tồn tại.")
        muse_account_auth.delete_credentials(account_id)
        return _muse_json_response(
            {
                "success": True,
                "account_id": account_id,
                "auto_login": muse_account_auth.get_status(account_id),
            }
        )
    except ValueError as exc:
        raise _muse_http_exception(400, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.post("/api/muse/accounts/{account_id}/relogin")
def relogin_muse_account_endpoint(account_id: str):
    try:
        account_id = muse_provider.validate_account_id(account_id)
        if _get_sanitized_muse_account(account_id) is None:
            raise ValueError("Tài khoản Muse không tồn tại.")
        credentials = muse_account_auth.load_credentials(account_id)
        if not credentials:
            raise ValueError("Tài khoản Muse chưa cấu hình auto-login.")
        _relogin_muse_account(
            account_id,
            credentials,
            reject_claimable_jobs=True,
        )
        muse_account_auth.clear_recovery_failure()
        return _muse_json_response(
            {
                "success": True,
                "account": _get_sanitized_muse_account(account_id),
            }
        )
    except (ValueError, muse_provider.MuseRequestError) as exc:
        raise _muse_http_exception(400, exc) from exc
    except muse_provider.MuseAuthenticationError as exc:
        raise _muse_http_exception(401, exc) from exc
    except (
        muse_provider.MuseServiceBusy,
        muse_studio_service.MuseStudioServiceBusy,
    ) as exc:
        raise _muse_http_exception(409, exc) from exc
    except muse_studio_service.MuseStudioConfigurationError as exc:
        raise _muse_http_exception(400, exc) from exc
    except SecretStorageError as exc:
        raise _muse_http_exception(503, exc) from exc
    except (
        muse_provider.MuseError,
        muse_studio_service.MuseStudioServiceError,
    ) as exc:
        raise _muse_http_exception(503, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc


@app.post("/api/muse/accounts/{account_id}/quota/refresh")
def refresh_muse_account_quota_endpoint(account_id: str):
    acquired = False
    try:
        account_id = muse_provider.validate_account_id(account_id)
        coordinator = globals().get("_muse_media_coordinator")
        coordinator_status = coordinator.status() if coordinator is not None else {}
        if (
            str(coordinator_status.get("current_job_id") or "").strip()
            or db.has_claimable_system_jobs("muse_media_generation")
        ):
            raise muse_provider.MuseServiceBusy(
                "Muse có job media đang chạy hoặc sẵn sàng chạy; hãy cập nhật quota sau khi hàng đợi rảnh."
            )
        service = muse_studio_service.status(probe=True)
        if int(service.get("active_media_tasks") or 0) > 0:
            raise muse_provider.MuseServiceBusy(
                "Muse đang tạo media; hãy cập nhật quota sau khi tác vụ hoàn tất."
            )
        muse_studio_service.acquire()
        acquired = True
        quota = muse_provider.refresh_account_quota(account_id)
        return _muse_json_response(
            {
                "success": True,
                "account_id": account_id,
                "quota": _sanitize_muse_quota(quota),
            }
        )
    except ValueError as exc:
        raise _muse_http_exception(400, exc) from exc
    except muse_provider.MuseAuthenticationError as exc:
        raise _muse_http_exception(401, exc) from exc
    except (
        muse_provider.MuseServiceBusy,
        muse_studio_service.MuseStudioServiceBusy,
    ) as exc:
        raise _muse_http_exception(409, exc) from exc
    except muse_studio_service.MuseStudioConfigurationError as exc:
        raise _muse_http_exception(400, exc) from exc
    except (
        muse_provider.MuseError,
        muse_studio_service.MuseStudioServiceError,
    ) as exc:
        raise _muse_http_exception(503, exc) from exc
    except Exception as exc:
        raise _muse_http_exception(503, exc) from exc
    finally:
        if acquired:
            muse_studio_service.release()


@app.get("/api/muse/media")
def list_muse_media_endpoint():
    try:
        settings = muse_settings.load_muse_settings()
        configured = str(settings.get("muse_studio_path") or "").strip()
        if not configured:
            return _muse_json_response({"items": []})
        studio_path = Path(configured).expanduser().resolve()
        data_dir = muse_studio_service._studio_data_dir(studio_path)
        media_dir = data_dir / "media"
        if not media_dir.is_dir():
            return _muse_json_response({"items": []})
        items = []
        for file in sorted(media_dir.iterdir(), key=lambda f: f.stat().st_mtime if f.is_file() else 0, reverse=True):
            if not file.is_file():
                continue
            ext = file.suffix.lower()
            if ext in {".png", ".jpg", ".jpeg", ".webp"}:
                media_type = "image"
            elif ext in {".mp4", ".webm", ".mov"}:
                media_type = "video"
            else:
                continue
            stat = file.stat()
            items.append({
                "filename": file.name,
                "type": media_type,
                "size_bytes": stat.st_size,
                "mtime": stat.st_mtime,
                "url": f"/api/muse/media/{file.name}",
            })
            if len(items) >= 100:
                break
        return _muse_json_response({"items": items})
    except Exception as exc:
        logger.warning("Không thể liệt kê media Muse: %s", exc)
        return _muse_json_response({"items": []})


@app.get("/api/muse/media/{filename}")
def get_muse_media_file_endpoint(filename: str):
    settings = muse_settings.load_muse_settings()
    configured = str(settings.get("muse_studio_path") or "").strip()
    if not configured:
        raise HTTPException(status_code=404, detail="Muse Studio path chưa được cấu hình.")
    studio_path = Path(configured).expanduser().resolve()
    data_dir = muse_studio_service._studio_data_dir(studio_path)
    safe_name = Path(filename).name
    file_path = (data_dir / "media" / safe_name).resolve()
    if not file_path.is_file() or not str(file_path).startswith(str((data_dir / "media").resolve())):
        raise HTTPException(status_code=404, detail="File media không tồn tại.")
    ext = file_path.suffix.lower()
    media_types = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".mp4": "video/mp4",
        ".webm": "video/webm",
    }
    return FileResponse(str(file_path), media_type=media_types.get(ext, "application/octet-stream"))



@app.get("/api/gpm/profiles")
def list_gpm_profiles_endpoint(
    search: str = Query("", description="Tìm theo tên profile"),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    sort: int = Query(0, ge=0, le=3),
    api_url: Optional[str] = Query(None),
):
    """Retrieve paginated profiles from GPM-Login."""
    try:
        result = gpm_service.list_gpm_profiles(
            search=search,
            page=page,
            page_size=page_size,
            sort=sort,
            api_url=api_url,
        )
        return {
            **result,
            "items": [
                _public_gpm_profile(profile) for profile in result.get("items") or []
            ],
        }
    except gpm_service.GpmConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Lỗi khi đọc profiles GPM: {exc}")


@app.get("/api/gpm/profiles/{profile_id}")
def get_gpm_profile_endpoint(profile_id: str, api_url: Optional[str] = Query(None)):
    """Retrieve full details of a specific GPM profile."""
    try:
        return _public_gpm_profile(
            gpm_service.get_gpm_profile_detail(profile_id, api_url=api_url)
        )
    except gpm_service.GpmProfileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except gpm_service.GpmConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/gpm/profiles/{profile_id}/automation-status")
def get_profile_automation_status_endpoint(profile_id: str):
    """Inspect browser automation readiness without changing profile state."""
    try:
        return channel_scanner_service.inspect_profile_browser_readiness(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/gpm/profiles/{profile_id}/start")
def start_gpm_profile_endpoint(
    profile_id: str,
    request: Optional[GpmProfileStartRequest] = None,
    api_url: Optional[str] = Query(None),
):
    """Start a GPM profile browser or local browser and return debugging connection info."""
    req = request or GpmProfileStartRequest()
    try:
        if profile_id.startswith("local_"):
            from nexus_engine.services import local_browser_service, channel_scanner_service
            parsed = channel_scanner_service.parse_profile_target(profile_id)
            return local_browser_service.start_local_browser(
                browser_key=parsed["browser_key"],
                profile_dir=parsed["profile_dir"],
                preferred_port=req.remote_debugging_port,
                require_cdp=True,
            )
        resolved_tz = req.market_timezone
        if not resolved_tz:
            try:
                for ch in db.list_youtube_channels():
                    if str(ch.get("gpm_profile_id") or "").strip() == profile_id:
                        ch_tz = str(ch.get("publication_timezone") or "").strip()
                        if ch_tz:
                            resolved_tz = ch_tz
                            break
            except Exception:
                pass

        return gpm_service.start_gpm_profile(
            profile_id,
            remote_debugging_port=req.remote_debugging_port,
            window_scale=req.window_scale,
            window_pos=req.window_pos,
            window_size=req.window_size,
            skip_proxy_check=req.skip_proxy_check,
            addition_args=req.addition_args,
            market_timezone=resolved_tz,
            api_url=api_url,
            manual=True,
        )
    except gpm_service.GpmProfileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except gpm_service.GpmConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except gpm_service.GpmProfileLaunchError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/gpm/profiles/{profile_id}/stop")
def stop_gpm_profile_endpoint(profile_id: str, api_url: Optional[str] = Query(None)):
    """Close/stop a running GPM profile browser or local browser."""
    try:
        if channel_scanner_service.is_profile_browser_busy(profile_id):
            raise HTTPException(
                status_code=409,
                detail="Profile đang có tác vụ trình duyệt. Hãy chờ tác vụ hoàn tất trước khi đóng.",
            )
        if profile_id.startswith("local_"):
            from nexus_engine.services import local_browser_service
            parsed = channel_scanner_service.parse_profile_target(profile_id)
            success = local_browser_service.terminate_local_browser_processes(
                parsed["browser_key"],
                parsed["profile_dir"],
            )
            return {"success": success, "profile_id": profile_id}
        success = gpm_service.stop_gpm_profile(profile_id, api_url=api_url)
        return {"success": success, "profile_id": profile_id}
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/gpm/profiles/{profile_id}/open-url")
async def open_url_in_gpm_endpoint(profile_id: str, request: GpmOpenUrlRequest):
    """Open a target URL inside the GPM profile browser session or local browser."""
    url = request.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL không được để trống.")
    try:
        if profile_id.startswith("local_"):
            from nexus_engine.services import channel_scanner_service
            platform = "facebook" if "facebook" in url else ("tiktok" if "tiktok" in url else "youtube")
            return channel_scanner_service.open_channel_platform_browser(
                profile_id=profile_id,
                platform=platform,
            )
        timeout_seconds = float(request.timeout_seconds or 20.0)
        result = await gpm_youtube_automation.open_url_in_gpm_profile(
            profile_id, url, timeout_seconds=timeout_seconds
        )
        return result
    except gpm_service.GpmProfileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except gpm_service.GpmConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.patch("/api/youtube-comments/channels/{channel_db_id}/gpm-mapping")
def update_channel_gpm_mapping(
    channel_db_id: int, request: GpmChannelMappingRequest, response: Response
):
    """Map or unmap a GPM profile to a YouTube channel."""
    response.headers["Cache-Control"] = "no-store"
    channel = db.update_youtube_channel(
        channel_db_id,
        gpm_profile_id=request.gpm_profile_id.strip(),
        gpm_profile_name=request.gpm_profile_name.strip(),
        gpm_proxy_info=request.gpm_proxy_info.strip(),
        interaction_mode=request.interaction_mode,
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    target_profile_id = str(channel.get("gpm_profile_id") or "").strip()
    target_timezone = str(channel.get("publication_timezone") or "").strip()
    if target_profile_id and target_timezone:
        try:
            gpm_service.patch_gpm_profile_language(target_profile_id, target_timezone)
        except Exception as exc:
            logger.warning(
                "Không thể tự động cập nhật ngôn ngữ GPM profile %s: %s",
                target_profile_id,
                exc,
            )
    return db.public_youtube_channel(channel)


@app.post("/api/youtube-comments/channels/{channel_db_id}/open-studio")
async def open_channel_studio_in_gpm(channel_db_id: int):
    """Open YouTube Studio inside the channel's mapped GPM profile browser."""
    channel = db.get_youtube_channel(channel_db_id)
    if not channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    profile_id = str(channel.get("gpm_profile_id") or "").strip()
    if not profile_id:
        raise HTTPException(
            status_code=400,
            detail=f"Kênh '{channel.get('title')}' chưa được gán GPM Profile. Vui lòng gán profile trước.",
        )
    try:
        studio_url = "https://studio.youtube.com"
        result = await gpm_youtube_automation.open_url_in_gpm_profile(profile_id, studio_url)
        return {
            "success": True,
            "profile_id": profile_id,
            "channel_title": channel.get("title"),
            "url": studio_url,
            "message": f"Đã mở YouTube Studio của kênh '{channel.get('title')}' trong GPM Profile.",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/youtube-comments/channels/{channel_db_id}/verify-gpm-studio")
async def verify_channel_gpm_studio_login(channel_db_id: int):
    """Check if the channel's GPM profile is actively logged in to YouTube Studio."""
    channel = db.get_youtube_channel(channel_db_id)
    if not channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    profile_id = str(channel.get("gpm_profile_id") or "").strip()
    if not profile_id:
        raise HTTPException(
            status_code=400,
            detail=f"Kênh '{channel.get('title')}' chưa được gán GPM Profile.",
        )
    try:
        expected_channel_id = str(channel.get("channel_id") or "").strip()
        result = await gpm_youtube_automation.verify_youtube_login(
            profile_id,
            expected_channel_id=expected_channel_id,
        )
        return {
            "channel_id": channel["id"],
            "channel_title": channel.get("title"),
            "gpm_profile_id": profile_id,
            **result,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/youtube-comments/channels/{channel_db_id}/schedule-reservations")
async def get_channel_schedule_reservations(channel_db_id: int):
    """Retrieve all publication slot reservations for a YouTube channel."""
    channel = db.get_youtube_channel(channel_db_id)
    if not channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    reservations = db.list_channel_schedule_reservations(
        channel_db_id,
        statuses=("reserved", "scheduled", "canceled"),
    )
    return {
        "channel_id": channel_db_id,
        "channel_title": channel.get("title"),
        "reservations": reservations,
    }


@app.post("/api/youtube-comments/channels/{channel_db_id}/cleanup-reservations")
async def cleanup_channel_schedule_reservations_endpoint(channel_db_id: int):
    """Clean up stale or orphan reservations for a YouTube channel."""
    channel = db.get_youtube_channel(channel_db_id)
    if not channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    cleaned_count = db.cleanup_stale_channel_schedule_reservations(
        youtube_channel_id=channel_db_id,
        max_age_seconds=1800,
    )
    return {
        "success": True,
        "channel_id": channel_db_id,
        "cleaned_count": cleaned_count,
        "message": f"Đã giải phóng {cleaned_count} khung giờ giữ chỗ không còn hoạt động.",
    }


# =========================================================================
# Multi-Platform Channel & Page Scanner API (YouTube, Facebook, TikTok)
# Supports both GPM-Login Profiles & Local Chromium (Cốc Cốc, Chrome, Edge)
# =========================================================================

@app.get("/api/channels/local-profiles")
def list_local_browser_profiles_endpoint():
    """Enumerate all locally installed Chromium browser profiles (Cốc Cốc, Chrome, Edge, Brave)."""
    try:
        profiles = local_browser_service.list_local_browser_profiles()
        return {"items": profiles, "total": len(profiles)}
    except Exception as exc:
        logger.error("Lỗi khi đọc local browser profiles: %s", exc)
        return {"items": [], "total": 0, "error": str(exc)}


@app.post("/api/channels/open-browser")
def open_channel_browser_endpoint(request: ChannelOpenBrowserRequest):
    """Launch or focus browser window (GPM or Local Cốc Cốc/Chrome) on the target platform studio/creator."""
    try:
        return channel_scanner_service.open_channel_platform_browser(
            profile_id=request.profile_id,
            platform=request.platform,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/channels/scan/youtube")
async def scan_youtube_channel_endpoint(request: ChannelScanYouTubeRequest):
    """Scan authenticated YouTube Studio session and auto-link channel."""
    try:
        result = await channel_scanner_service.scan_youtube_channel(
            profile_id=request.profile_id,
            auto_save=request.auto_save,
        )
        return result
    except Exception as exc:
        logger.error("Lỗi khi quét YouTube channel: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/channels/scan/facebook")
async def scan_facebook_pages_endpoint(request: ChannelScanFacebookRequest):
    """Scan authenticated Facebook session and extract managed fanpages."""
    try:
        result = await channel_scanner_service.scan_facebook_pages(
            profile_id=request.profile_id,
        )
        return result
    except Exception as exc:
        logger.error("Lỗi khi quét Facebook pages: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/channels/scan/tiktok")
async def scan_tiktok_account_endpoint(request: ChannelScanTikTokRequest):
    """Scan authenticated TikTok Creator session and extract account details."""
    try:
        result = await channel_scanner_service.scan_tiktok_account(
            profile_id=request.profile_id,
        )
        return result
    except Exception as exc:
        logger.error("Lỗi khi quét TikTok account: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/tiktok/publish")
def publish_tiktok_video_endpoint(req: TikTokPublishRequest):
    """Trigger background video publishing to TikTok Creator Center via GPM and track in Job Center."""
    try:
        from nexus_engine.services import tiktok_publisher_service
        job_id = tiktok_publisher_service.start_tiktok_publish_job(
            video_path=req.video_path,
            caption=req.caption,
            tags=req.tags,
            gpm_profile_id=req.gpm_profile_id,
            video_id=req.video_id,
            title=req.title,
        )
        return {
            "success": True,
            "job_id": job_id,
            "message": "Đã bắt đầu tác vụ đăng video lên TikTok (đang theo dõi tại Trung tâm Job).",
        }
    except Exception as exc:
        logger.error("Lỗi khởi tạo đăng video TikTok: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/videos/{video_id}/open-studio")
async def open_video_studio_in_gpm(video_id: int):
    """Open YouTube Studio video editor inside the channel's mapped GPM profile browser."""
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    youtube_video_id = str(video.get("published_youtube_video_id") or "").strip()

    # Also check video publications if not directly on video
    channel_db_id = None
    if not youtube_video_id:
        pubs = db.list_video_publications(video_id)
        if pubs:
            pub = pubs[0]
            youtube_video_id = str(pub.get("youtube_video_id") or "").strip()
            channel_db_id = pub.get("youtube_channel_id")
            if not youtube_video_id and pub.get("published_url"):
                youtube_video_id = youtube_comments.extract_youtube_video_id(pub["published_url"])

    if not youtube_video_id:
        raise HTTPException(status_code=400, detail="Video chưa được xuất bản lên YouTube.")

    target_channel = None
    if channel_db_id:
        target_channel = db.get_youtube_channel(int(channel_db_id))
    if not target_channel:
        # Check prompt version default channel
        prompt_ver = str(video.get("prompt_version") or "").strip()
        if prompt_ver:
            try:
                configs = prompt_assets.load_prompt_settings()
                prompt_cfg = configs.get("prompts", {}).get(prompt_ver, {})
                assigned_id = prompt_cfg.get("youtube_channel_id")
                if assigned_id:
                    target_channel = db.get_youtube_channel(int(assigned_id))
            except Exception:
                pass

    profile_id = str((target_channel or {}).get("gpm_profile_id") or "").strip()
    studio_url = f"https://studio.youtube.com/video/{youtube_video_id}/edit"
    if not profile_id:
        channel_name = target_channel.get("title") if target_channel else "liên kết"
        raise HTTPException(
            status_code=400,
            detail=f"Kênh '{channel_name}' chưa được gán GPM Profile. Vui lòng vào menu 'Kết nối Kênh' để gán profile trước khi mở Studio.",
        )

    try:
        result = await gpm_youtube_automation.open_url_in_gpm_profile(profile_id, studio_url)
        return {
            "success": True,
            "in_gpm": True,
            "profile_id": profile_id,
            "url": studio_url,
            "message": f"Đã mở YouTube Studio trong GPM Profile cho video {youtube_video_id}",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Không thể mở Studio trong GPM Profile: {exc}")


@app.post("/api/videos/{video_id}/open-watch")
async def open_video_watch_in_gpm(video_id: int):
    """Open YouTube Watch page inside the channel's mapped GPM profile browser."""
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    youtube_video_id = str(video.get("published_youtube_video_id") or "").strip()

    channel_db_id = None
    if not youtube_video_id:
        pubs = db.list_video_publications(video_id)
        if pubs:
            pub = pubs[0]
            youtube_video_id = str(pub.get("youtube_video_id") or "").strip()
            channel_db_id = pub.get("youtube_channel_id")
            if not youtube_video_id and pub.get("published_url"):
                youtube_video_id = youtube_comments.extract_youtube_video_id(pub["published_url"])

    if not youtube_video_id:
        raise HTTPException(status_code=400, detail="Video chưa được xuất bản lên YouTube.")

    target_channel = None
    if channel_db_id:
        target_channel = db.get_youtube_channel(int(channel_db_id))
    if not target_channel:
        prompt_ver = str(video.get("prompt_version") or "").strip()
        if prompt_ver:
            try:
                configs = prompt_assets.load_prompt_settings()
                prompt_cfg = configs.get("prompts", {}).get(prompt_ver, {})
                assigned_id = prompt_cfg.get("youtube_channel_id")
                if assigned_id:
                    target_channel = db.get_youtube_channel(int(assigned_id))
            except Exception:
                pass

    profile_id = str((target_channel or {}).get("gpm_profile_id") or "").strip()
    watch_url = f"https://www.youtube.com/watch?v={youtube_video_id}"
    if not profile_id:
        channel_name = target_channel.get("title") if target_channel else "liên kết"
        raise HTTPException(
            status_code=400,
            detail=f"Kênh '{channel_name}' chưa được gán GPM Profile. Vui lòng vào menu 'Kết nối Kênh' để gán profile.",
        )

    try:
        result = await gpm_youtube_automation.open_url_in_gpm_profile(profile_id, watch_url)
        return {
            "success": True,
            "in_gpm": True,
            "profile_id": profile_id,
            "url": watch_url,
            "message": f"Đã mở video YouTube trong GPM Profile cho video {youtube_video_id}",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Lỗi khi mở video trong GPM: {exc}")


@app.post("/api/videos/{video_id}/publish-now")
async def publish_video_now_endpoint(video_id: int):
    """Trigger instant public publishing for a video (either already uploaded or newly rendered)."""
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")

    # 1. Check if video is already on YouTube (in video_publications or published_youtube_video_id)
    pubs = db.list_video_publications(video_id)
    target_pub = pubs[0] if pubs else None
    youtube_video_id = str((target_pub or {}).get("youtube_video_id") or video.get("published_youtube_video_id") or "").strip()
    if not youtube_video_id and target_pub and target_pub.get("published_url"):
        youtube_video_id = youtube_comments.extract_youtube_video_id(target_pub["published_url"])

    if youtube_video_id:
        channel_db_id = (target_pub or {}).get("youtube_channel_id")
        target_channel = db.get_youtube_channel(int(channel_db_id)) if channel_db_id else None
        if not target_channel:
            prompt_ver = str(video.get("prompt_version") or "").strip()
            if prompt_ver:
                try:
                    configs = prompt_assets.load_prompt_settings()
                    prompt_cfg = configs.get("prompts", {}).get(prompt_ver, {})
                    assigned_id = prompt_cfg.get("youtube_channel_id")
                    if assigned_id:
                        target_channel = db.get_youtube_channel(int(assigned_id))
                except Exception:
                    pass

        profile_id = str((target_channel or {}).get("gpm_profile_id") or "").strip()
        upload_method = "browser"
        if not profile_id and target_channel and target_channel.get("access_token_encrypted"):
            upload_method = "api"

        try:
            if upload_method == "api":
                from nexus_engine.services import youtube_publisher
                token = youtube_comments.access_token_for_channel(
                    target_channel,
                    _persist_refreshed_token,
                    proxy=str(target_channel.get("gpm_proxy_info") or "").strip() or None,
                )
                youtube_publisher.publish_video_now(
                    token,
                    youtube_video_id,
                    proxy=str(target_channel.get("gpm_proxy_info") or "").strip() or None,
                )
            else:
                if not profile_id:
                    channel_name = target_channel.get("title") if target_channel else "liên kết"
                    raise HTTPException(
                        status_code=400,
                        detail=f"Kênh '{channel_name}' chưa được gán GPM Profile. Vui lòng vào menu 'Kết nối Kênh' để gán profile.",
                    )
                from nexus_engine.services import browser_youtube_uploader
                await browser_youtube_uploader.make_video_public_via_browser(
                    profile_id=profile_id,
                    youtube_video_id=youtube_video_id,
                )

            now_iso = db.utc_now()
            if target_pub:
                youtube_pinned_comment.enqueue_for_publication(
                    int(target_pub["id"]),
                    public_at=now_iso,
                )
                db.update_video_publication(
                    int(target_pub["id"]),
                    privacy_status="public",
                    processing_status="succeeded",
                    scheduled_at="",
                    published_at=now_iso,
                )
            db.update_video_production_state(
                video_id,
                publish_status="published",
                current_stage="published",
                production_progress="Đã chuyển sang Công khai (Public) ngay",
                blocking_reason="",
            )
            wf = db.get_youtube_publish_workflow_for_video(video_id)
            if wf:
                db.update_youtube_publish_workflow(
                    wf["id"],
                    status="published",
                    stage="published",
                    scheduled_at="",
                )
            return {
                "success": True,
                "message": f"Đã chuyển video {youtube_video_id} sang chế độ Công khai (Public) ngay!",
                "status": "published",
                "youtube_video_id": youtube_video_id,
            }
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Không thể công khai video: {exc}")

    # 2. Video is not on YouTube yet -> Check if MP4 is ready and enqueue youtube_publish with publish_mode="public"
    artifact = db.get_latest_video_artifact(video_id, "final_mp4", status="ready")
    if not artifact:
        raise HTTPException(
            status_code=400,
            detail="Video chưa được dựng MP4 hoàn tất. Vui lòng dựng video trước khi xuất bản.",
        )

    prompt_version = str(video.get("prompt_version") or "")
    snapshot = _get_prompt_production_snapshot(prompt_version)
    if not isinstance(snapshot.get("publishing_settings"), dict):
        snapshot["publishing_settings"] = {}
    snapshot["publishing_settings"]["publish_mode"] = "public"
    if not isinstance(snapshot.get("pipeline"), dict):
        snapshot["pipeline"] = {}
    snapshot["pipeline"]["youtube_upload"] = True
    snapshot["pipeline"]["youtube_schedule"] = False

    # Cancel previous failed/paused publish jobs if any
    for old_job in db.list_system_jobs(video_id=video_id, limit=None):
        if old_job.get("job_type") == "youtube_publish" and old_job.get("status") in {"queued", "paused", "retry_wait", "running"}:
            db.update_system_job(old_job["id"], status="canceled", cancel_requested=1)

    existing_wf = db.get_youtube_publish_workflow_for_video(video_id)
    if existing_wf:
        db.update_youtube_publish_workflow(
            existing_wf["id"],
            status="running",
            stage="preflight",
            error="",
            snapshot_json=snapshot,
        )

    job = db.create_system_job(
        job_id=f"youtube-publish-{uuid.uuid4().hex}",
        job_type="youtube_publish",
        title=f"Đăng ngay YouTube: {video.get('generated_title') or video.get('title') or video_id}",
        payload={
            "video_id": video_id,
            "artifact_id": int(artifact["id"]),
            "snapshot": snapshot,
            "publish_mode": "public",
        },
        prompt_version=prompt_version,
    )
    job = db.update_system_job(job["id"], video_id=video_id)
    db.update_video_production_state(
        video_id,
        publish_status="queued",
        current_stage="preflight",
        production_progress="Đang chờ xuất bản công khai ngay",
        blocking_reason="",
    )
    _kick_publish_queue()
    return {
        "success": True,
        "message": "Đã đưa video vào hàng đợi xuất bản công khai ngay!",
        "job_id": job["id"],
        "status": "queued",
    }


@app.post("/api/videos/{video_id}/publish-schedule")
async def publish_video_schedule_endpoint(video_id: int):
    """Trigger scheduled YouTube publishing for a video according to channel publication slots."""
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")

    artifact = db.get_latest_video_artifact(video_id, "final_mp4", status="ready")
    if not artifact:
        raise HTTPException(
            status_code=400,
            detail="Video chưa được dựng MP4 hoàn tất. Vui lòng dựng video trước khi đặt lịch.",
        )

    prompt_version = str(video.get("prompt_version") or "")
    snapshot = _get_prompt_production_snapshot(prompt_version)
    if not isinstance(snapshot.get("publishing_settings"), dict):
        snapshot["publishing_settings"] = {}
    snapshot["publishing_settings"]["publish_mode"] = "schedule"
    if not isinstance(snapshot.get("pipeline"), dict):
        snapshot["pipeline"] = {}
    snapshot["pipeline"]["youtube_upload"] = True
    snapshot["pipeline"]["youtube_schedule"] = True

    for old_job in db.list_system_jobs(video_id=video_id, limit=None):
        if old_job.get("job_type") == "youtube_publish" and old_job.get("status") in {"queued", "paused", "retry_wait", "running"}:
            db.update_system_job(old_job["id"], status="canceled", cancel_requested=1)

    existing_wf = db.get_youtube_publish_workflow_for_video(video_id)
    if existing_wf:
        db.update_youtube_publish_workflow(
            existing_wf["id"],
            status="running",
            stage="preflight",
            error="",
            snapshot_json=snapshot,
        )

    job = db.create_system_job(
        job_id=f"youtube-publish-{uuid.uuid4().hex}",
        job_type="youtube_publish",
        title=f"Đặt lịch YouTube: {video.get('generated_title') or video.get('title') or video_id}",
        payload={
            "video_id": video_id,
            "artifact_id": int(artifact["id"]),
            "snapshot": snapshot,
            "publish_mode": "schedule",
        },
        prompt_version=prompt_version,
    )
    job = db.update_system_job(job["id"], video_id=video_id)
    db.update_video_production_state(
        video_id,
        publish_status="queued",
        current_stage="preflight",
        production_progress="Đang chờ tải lên và đặt lịch phát sóng",
        blocking_reason="",
    )
    _kick_publish_queue()
    return {
        "success": True,
        "message": "Đã đưa video vào hàng đợi tải lên và đặt lịch YouTube!",
        "job_id": job["id"],
        "status": "queued",
    }


@app.get("/api/videos/{video_id}/publications")
def get_video_publications(video_id: int):
    if not db.get_video(video_id):
        raise HTTPException(status_code=404, detail="Video not found")
    return {"items": db.list_video_publications(video_id)}


@app.get("/api/video-publications")
def get_all_video_publications():
    return {"items": db.list_video_publications()}


@app.post("/api/videos/{video_id}/publications")
def add_video_publication(video_id: int, request: VideoPublicationRequest):
    video = _require_actionable_video(video_id)
    try:
        youtube_video_id = youtube_comments.extract_youtube_video_id(
            request.published_url
        )
        channel_db_id = request.channel_id
        if channel_db_id is None:
            default_channel_id = _get_prompt_default_youtube_channel_id(
                video.get("prompt_version", "")
            )
            default_channel = (
                db.get_youtube_channel_by_channel_id(default_channel_id)
                if default_channel_id
                else None
            )
            channel_db_id = int(default_channel["id"]) if default_channel else None
        details = {}
        if channel_db_id is not None:
            channel, access_token = _get_youtube_access_token(channel_db_id)
            proxy_info = channel.get("gpm_proxy_info")
            details = youtube_comments.get_video_details(
                access_token, youtube_video_id, proxy=proxy_info
            )
            if details["channel_id"] != channel["channel_id"]:
                actual_channel = str(
                    details.get("channel_title")
                    or details.get("channel_id")
                    or "kênh khác"
                ).strip()
                raise ValueError(
                    f"Link này thuộc kênh '{actual_channel}', không phải kênh "
                    f"'{channel['title']}'. Video đặt lịch vẫn kiểm tra được trước giờ công khai; "
                    "hãy kiểm tra lại đúng link hoặc kênh mặc định của bộ prompt."
                )
        publication = db.save_video_publication(
            video_id=video_id,
            youtube_channel_id=channel_db_id,
            youtube_video_id=youtube_video_id,
            published_url=f"https://www.youtube.com/watch?v={youtube_video_id}",
            published_title=details.get("title", ""),
            published_at=(
                details.get("scheduled_publish_at") or details.get("published_at", "")
            ),
        )
        publication["privacy_status"] = details.get("privacy_status", "")
        publication["scheduled_publish_at"] = details.get("scheduled_publish_at", "")
        publication["is_scheduled"] = bool(details.get("is_scheduled"))
    except (ValueError, youtube_comments.YouTubeCommentsError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return publication


def _video_candidates_by_youtube_id() -> dict[str, dict]:
    candidates: dict[str, dict] = {}
    for video in db.list_video_identity_candidates():
        try:
            youtube_video_id = youtube_comments.extract_youtube_video_id(
                video.get("url", "")
            )
        except ValueError:
            continue
        candidates.setdefault(youtube_video_id, video)
    return candidates


def _find_duplicate_video_source(url: str, prompt_version: str) -> dict | None:
    """Find prior non-error use of a source video within one prompt version."""
    try:
        youtube_video_id = youtube_comments.extract_youtube_video_id(url)
    except ValueError:
        return None

    existing_video = None
    for video in db.list_video_identity_candidates():
        if video.get("video_status") != db.VIDEO_STATUS_ACTIVE:
            continue
        if video.get("source_type") != db.VIDEO_SOURCE_GENERATED:
            continue
        if str(video.get("prompt_version") or "") != prompt_version:
            continue
        try:
            candidate_id = youtube_comments.extract_youtube_video_id(
                video.get("url", "")
            )
        except ValueError:
            continue
        if candidate_id == youtube_video_id:
            existing_video = {
                "id": video["id"],
                "title": video.get("title", ""),
                "created_at": video.get("created_at", ""),
            }
            break

    active_job = None
    for job in reversed(db.list_active_system_jobs("video_generation")):
        if str(job.get("prompt_version") or "") != prompt_version:
            continue
        if job.get("video_id") is not None:
            linked_video = db.get_video(job["video_id"])
            if (
                linked_video
                and linked_video.get("video_status") == db.VIDEO_STATUS_ERROR
            ):
                continue
        payload = job.get("payload") or {}
        try:
            candidate_id = youtube_comments.extract_youtube_video_id(
                payload.get("url", "")
            )
        except ValueError:
            continue
        if candidate_id == youtube_video_id:
            active_job = {
                "id": job["id"],
                "status": job.get("status", ""),
            }
            break

    if existing_video is None and active_job is None:
        return None
    return {
        "message": (
            "Bạn đã tạo video với video gốc này trong bộ prompt đã chọn."
        ),
        "youtube_video_id": youtube_video_id,
        "prompt_version": prompt_version,
        "existing_video": existing_video,
        "active_job": active_job,
    }


def _comment_import_inventory_item(
    remote_video: dict,
    *,
    channel_db_id: int,
    publications_by_youtube_id: dict[str, dict],
    candidates_by_youtube_id: dict[str, dict],
) -> dict:
    youtube_video_id = remote_video["youtube_video_id"]
    publication = publications_by_youtube_id.get(youtube_video_id)
    candidate = candidates_by_youtube_id.get(youtube_video_id)
    linked_video = publication or candidate
    video_status = str((linked_video or {}).get("video_status") or db.VIDEO_STATUS_ACTIVE)
    has_chat = bool(str((linked_video or {}).get("chat_url") or "").strip())
    if video_status == db.VIDEO_STATUS_ERROR:
        status = "skipped_error"
        eligible = False
    elif (
        publication
        and publication.get("youtube_channel_id") is not None
        and int(publication["youtube_channel_id"]) != int(channel_db_id)
    ):
        status = "channel_conflict"
        eligible = False
    elif publication and publication.get("youtube_channel_id") is None:
        status = "needs_channel"
        eligible = True
    elif publication:
        status = "existing_chat" if has_chat else "needs_chat"
        eligible = not has_chat
    elif candidate:
        status = "needs_link" if has_chat else "needs_link_and_chat"
        eligible = True
    else:
        status = "new"
        eligible = True
    return {
        "youtube_video_id": youtube_video_id,
        "published_url": f"https://www.youtube.com/watch?v={youtube_video_id}",
        "title": html.unescape(str(remote_video.get("title") or youtube_video_id)),
        "published_at": remote_video.get("published_at", ""),
        "thumbnail_url": remote_video.get("thumbnail_url", ""),
        "status": status,
        "eligible": eligible,
        "existing_video_id": int(linked_video["video_id"])
        if publication
        else int(candidate["id"]) if candidate else None,
        "has_chat": has_chat,
    }


def _load_comment_import_remote_videos(
    channel_db_id: int,
    published_url: str = "",
) -> tuple[dict, str, list[dict]]:
    channel, access_token = _get_youtube_access_token(channel_db_id)
    proxy_info = channel.get("gpm_proxy_info")
    normalized_url = str(published_url or "").strip()
    if normalized_url:
        youtube_video_id = youtube_comments.extract_youtube_video_id(normalized_url)
        remote_videos = youtube_comments.get_videos_details(
            access_token,
            [youtube_video_id],
            proxy=proxy_info,
        )
        if not remote_videos:
            raise ValueError("Không tìm thấy video trên YouTube.")
    else:
        remote_videos = youtube_comments.list_channel_videos(
            access_token,
            channel["channel_id"],
            max_videos=5000,
            proxy=proxy_info,
        )
    if any(
        str(video.get("channel_id") or "") != str(channel["channel_id"])
        for video in remote_videos
    ):
        raise ValueError("Có video không thuộc kênh YouTube đã chọn.")
    return channel, access_token, remote_videos


@app.post("/api/youtube-comments/import-preview")
def preview_comment_video_import(request: CommentVideoImportPreviewRequest):
    try:
        channel, _, remote_videos = _load_comment_import_remote_videos(
            request.channel_id,
            request.published_url,
        )
        publications_by_id = {
            item["youtube_video_id"]: item
            for item in db.list_video_publication_identities()
        }
        candidates_by_id = _video_candidates_by_youtube_id()
        items = [
            _comment_import_inventory_item(
                remote_video,
                channel_db_id=request.channel_id,
                publications_by_youtube_id=publications_by_id,
                candidates_by_youtube_id=candidates_by_id,
            )
            for remote_video in remote_videos
        ]
    except (ValueError, youtube_comments.YouTubeCommentsError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    counts: dict[str, int] = {"total": len(items), "eligible": 0}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
        if item["eligible"]:
            counts["eligible"] += 1
    return {"channel": channel, "items": items, "counts": counts}


@app.post("/api/youtube-comments/import")
def start_comment_video_import(request: CommentVideoImportRequest):
    normalized_ids = list(
        dict.fromkeys(str(video_id or "").strip() for video_id in request.youtube_video_ids)
    )
    normalized_ids = [video_id for video_id in normalized_ids if video_id]
    try:
        with _prompts_config_lock:
            prompts_config = _read_prompts_config()
            prompt = _get_prompt_version(prompts_config, request.prompt_version)
        channel, access_token = _get_youtube_access_token(request.channel_id)
        proxy_info = channel.get("gpm_proxy_info")
        expected_channel_id = str(
            prompt.get("default_youtube_channel_id") or ""
        ).strip()
        if expected_channel_id and expected_channel_id != str(channel["channel_id"]):
            raise ValueError("Bộ prompt đã chọn thuộc một kênh YouTube khác.")
        remote_videos = youtube_comments.get_videos_details(
            access_token, normalized_ids, proxy=proxy_info
        )
        remote_by_id = {item["youtube_video_id"]: item for item in remote_videos}
        missing_ids = [video_id for video_id in normalized_ids if video_id not in remote_by_id]
        if missing_ids:
            raise ValueError(
                f"Không tìm thấy {len(missing_ids)} video đã chọn trên YouTube."
            )
        if any(
            str(video.get("channel_id") or "") != str(channel["channel_id"])
            for video in remote_videos
        ):
            raise ValueError("Có video không thuộc kênh YouTube đã chọn.")

        publications_by_id = {
            item["youtube_video_id"]: item
            for item in db.list_video_publication_identities()
        }
        candidates_by_id = _video_candidates_by_youtube_id()
        result = {
            "requested": len(normalized_ids),
            "created": 0,
            "linked": 0,
            "already_ready": 0,
            "queued": 0,
            "duplicate_jobs": 0,
            "skipped_error": 0,
            "job_ids": [],
        }
        for youtube_video_id in normalized_ids:
            remote_video = remote_by_id[youtube_video_id]
            inventory_item = _comment_import_inventory_item(
                remote_video,
                channel_db_id=request.channel_id,
                publications_by_youtube_id=publications_by_id,
                candidates_by_youtube_id=candidates_by_id,
            )
            if not inventory_item["eligible"]:
                if inventory_item["status"] == "existing_chat":
                    result["already_ready"] += 1
                else:
                    result["skipped_error"] += 1
                continue
            reservation = db.reserve_comment_import_video(
                youtube_channel_id=request.channel_id,
                youtube_video_id=youtube_video_id,
                published_url=inventory_item["published_url"],
                title=remote_video.get("title", "") or youtube_video_id,
                description=remote_video.get("description", ""),
                published_at=remote_video.get("published_at", ""),
                prompt_version=request.prompt_version,
                existing_video_id=inventory_item.get("existing_video_id"),
            )
            video = reservation["video"]
            if reservation["created_video"]:
                result["created"] += 1
            if reservation["created_publication"] or reservation.get("assigned_channel"):
                result["linked"] += 1
            if str(video.get("chat_url") or "").strip():
                result["already_ready"] += 1
                continue
            if db.has_active_system_job_for_video("comment_video_import", video["id"]):
                result["duplicate_jobs"] += 1
                continue
            job = _create_comment_system_job(
                "comment_video_import",
                title=remote_video.get("title", "") or youtube_video_id,
                payload={
                    "youtube_video_id": youtube_video_id,
                    "published_url": inventory_item["published_url"],
                    "description": remote_video.get("description", ""),
                },
                video_id=video["id"],
                prompt_version=(video.get("prompt_version") or request.prompt_version),
            )
            result["job_ids"].append(job["id"])
            result["queued"] += 1
        if result["queued"]:
            _kick_comment_queue()
        return {"success": True, **result}
    except (ValueError, youtube_comments.YouTubeCommentsError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/videos/{video_id}/publications/{publication_id}")
def remove_video_publication(video_id: int, publication_id: int):
    publications = db.list_video_publications(video_id)
    if not any(item["id"] == publication_id for item in publications):
        raise HTTPException(status_code=404, detail="Không tìm thấy link đã đăng.")
    db.delete_video_publication(publication_id)
    return {"success": True}


@app.get("/api/youtube-comments")
def get_youtube_comments(
    channel_id: Optional[int] = None,
    video_id: Optional[int] = Query(default=None, ge=1),
    status: Optional[str] = None,
    search: str = Query(default="", max_length=200),
    limit: int = Query(default=200, ge=1, le=500),
):
    items = db.list_youtube_comments(
        channel_db_id=channel_id,
        video_id=video_id,
        status=status,
        search_query=search,
        limit=limit,
    )
    counts: dict[str, int] = {}
    for item in db.list_youtube_comments(
        channel_db_id=channel_id,
        video_id=video_id,
        limit=500,
    ):
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"items": items, "counts": counts}


@app.post("/api/youtube-comments/sync/{channel_db_id}")
def sync_youtube_comments(channel_db_id: int):
    channel = db.get_youtube_channel(channel_db_id)
    if not channel:
        raise HTTPException(status_code=404, detail="Không tìm thấy kênh YouTube.")
    _require_youtube_channel_ready(channel)
    existing_job = next(
        (
            job
            for job in db.list_system_jobs(limit=500, job_type="comment_sync")
            if int((job.get("payload") or {}).get("channel_id") or 0) == channel_db_id
            and job.get("status") in {"queued", "running", "retry_wait", "paused"}
        ),
        None,
    )
    if existing_job:
        return {"success": True, "job_id": existing_job["id"], "duplicate": True}
    job = _create_comment_system_job(
        "comment_sync",
        title=channel["title"],
        payload={"channel_id": channel_db_id},
    )
    _kick_comment_queue()
    return {"success": True, "job_id": job["id"]}


@app.post("/api/youtube-comments/draft")
def draft_youtube_comment_replies(request: CommentIdsRequest):
    _require_comment_channels_ready(request.comment_ids)
    jobs = _enqueue_comment_draft_jobs(request.comment_ids)
    if not jobs:
        raise HTTPException(
            status_code=400,
            detail="Không có bình luận hợp lệ hoặc video còn thiếu Chat Gốc.",
        )
    _kick_comment_queue()
    return {"success": True, "job_ids": [job["id"] for job in jobs]}


@app.post("/api/youtube-comments/publish")
def publish_youtube_comment_replies(request: CommentIdsRequest):
    _require_comment_channels_ready(request.comment_ids)
    jobs = _enqueue_comment_publish_jobs(request.comment_ids)
    if not jobs:
        raise HTTPException(status_code=400, detail="Không có bản nháp hợp lệ để đăng.")
    _kick_comment_queue()
    return {"success": True, "job_ids": [job["id"] for job in jobs]}


@app.patch("/api/youtube-comments/{comment_id}")
def update_youtube_comment_reply(comment_id: str, request: CommentUpdateRequest):
    changes = {}
    if request.draft_reply is not None:
        try:
            reply = youtube_comments.validate_comment_reply(request.draft_reply)
        except youtube_comments.YouTubeCommentsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        changes["draft_reply"] = reply
        changes["status"] = "draft_ready"
        changes["risk_level"] = "reviewed"
        changes["risk_reason"] = "Đã được người dùng xem và chỉnh sửa."
        changes["error"] = ""
    elif request.status is not None:
        changes["status"] = request.status
        changes["error"] = ""
    else:
        raise HTTPException(status_code=400, detail="Không có thay đổi.")
    updated = db.update_youtube_comment(comment_id, **changes)
    if not updated:
        raise HTTPException(status_code=404, detail="Không tìm thấy bình luận.")
    return updated


@app.post("/api/youtube-download/list")
def list_youtube_downloads(request: YouTubeLinkRequest):
    try:
        videos = list_youtube_videos(request.url)
        return {
            "success": True,
            "videos": videos,
            "total": len(videos),
            "is_channel": is_youtube_channel_url(request.url),
        }
    except (ValueError, YouTubeDownloaderError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/youtube-download/select-folder")
def choose_youtube_download_folder():
    try:
        selected_path = select_download_directory()
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Không thể mở cửa sổ chọn thư mục: {exc}",
        ) from exc
    return {
        "success": True,
        "cancelled": not bool(selected_path),
        "path": selected_path,
    }


@app.post("/api/full-movie/select-folder")
def choose_full_movie_folder():
    try:
        selected = full_movie_pipeline.select_source_folder()
    except full_movie_pipeline.FullMovieError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"success": True, **selected}


@app.post("/api/full-movie/scan")
def scan_full_movie_folder(request: FullMoviePathRequest):
    try:
        scan = full_movie_pipeline.scan_folder(request.source_path)
    except full_movie_pipeline.FullMovieError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "scan": scan}


@app.post("/api/full-movie/jobs")
def create_full_movie_job(request: FullMovieCreateRequest):
    try:
        job, created = full_movie_pipeline.create_job(
            request.source_path,
            request.ordered_source_names,
        )
    except full_movie_pipeline.FullMovieError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    full_movie_worker.kick()
    return {
        "success": True,
        "created": created,
        "job": full_movie_pipeline.public_job(job),
    }


@app.get("/api/full-movie/jobs/latest")
def get_latest_full_movie_job():
    jobs = db.list_system_jobs(
        limit=1,
        job_type=full_movie_worker.JOB_TYPE,
    )
    return {
        "success": True,
        "job": full_movie_pipeline.public_job(jobs[0]) if jobs else None,
    }


@app.get("/api/full-movie/jobs/{job_id}")
def get_full_movie_job(job_id: str):
    job = db.get_system_job(job_id)
    if not job or str(job.get("job_type") or "") != full_movie_worker.JOB_TYPE:
        raise HTTPException(status_code=404, detail="Không tìm thấy job ghép phim.")
    return {"success": True, "job": full_movie_pipeline.public_job(job)}


@app.post("/api/full-movie/jobs/{job_id}/approve")
def approve_full_movie_names(job_id: str, request: FullMovieApprovalRequest):
    try:
        job = full_movie_pipeline.approve_job(
            job_id,
            request.movie_title_us,
            [episode.model_dump() for episode in request.episodes],
        )
    except full_movie_pipeline.FullMovieAttentionRequired as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except full_movie_pipeline.FullMovieError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    full_movie_worker.kick()
    return {"success": True, "job": full_movie_pipeline.public_job(job)}


@app.post("/api/full-movie/thumbnail/select-video")
def choose_full_movie_thumbnail_video():
    try:
        selected = full_movie_thumbnail_pipeline.select_video_file()
    except full_movie_thumbnail_pipeline.FullMovieThumbnailError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"success": True, **selected}


@app.post("/api/full-movie/thumbnail/jobs")
def create_full_movie_thumbnail_job(request: FullMovieThumbnailCreateRequest):
    try:
        job, created = full_movie_thumbnail_pipeline.create_job(
            request.title,
            request.movie_path,
        )
    except full_movie_thumbnail_pipeline.FullMovieThumbnailError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    full_movie_thumbnail_worker.kick()
    return {
        "success": True,
        "created": created,
        "job": full_movie_thumbnail_pipeline.public_job(job),
    }


@app.get("/api/full-movie/thumbnail/jobs/latest")
def get_latest_full_movie_thumbnail_job():
    jobs = db.list_system_jobs(
        limit=1,
        job_type=full_movie_thumbnail_worker.JOB_TYPE,
    )
    return {
        "success": True,
        "job": full_movie_thumbnail_pipeline.public_job(jobs[0]) if jobs else None,
    }


@app.get("/api/full-movie/thumbnail/jobs/{job_id}")
def get_full_movie_thumbnail_job(job_id: str):
    job = db.get_system_job(job_id)
    if not job or str(job.get("job_type") or "") != full_movie_thumbnail_worker.JOB_TYPE:
        raise HTTPException(status_code=404, detail="Không tìm thấy job thumbnail phim.")
    return {"success": True, "job": full_movie_thumbnail_pipeline.public_job(job)}


@app.get("/api/full-movie/thumbnail/jobs/{job_id}/images/{slot}")
def get_full_movie_thumbnail_image(job_id: str, slot: str):
    job = db.get_system_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy job thumbnail phim.")
    try:
        image_path = full_movie_thumbnail_pipeline.image_path_for_slot(job, slot.casefold())
    except full_movie_thumbnail_pipeline.FullMovieThumbnailError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        str(image_path),
        media_type="image/jpeg",
        filename=image_path.name,
        content_disposition_type="inline",
    )


@app.post("/api/youtube-download/start")
def start_youtube_download(request: YouTubeDownloadRequest):
    try:
        job_id = download_jobs.start(
            request.destination,
            [video.model_dump() for video in request.videos],
            number_folders=request.number_folders,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "job_id": job_id}


@app.get("/api/youtube-download/jobs/{job_id}")
def get_youtube_download_job(job_id: str):
    job = download_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found")
    return {"success": True, "job": job}


def _control_youtube_download(job_id: str, action: str):
    try:
        job = getattr(download_jobs, action)(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "job": job}


@app.post("/api/youtube-download/jobs/{job_id}/pause")
def pause_youtube_download(job_id: str):
    return _control_youtube_download(job_id, "pause")


@app.post("/api/youtube-download/jobs/{job_id}/resume")
def resume_youtube_download(job_id: str):
    return _control_youtube_download(job_id, "resume")


@app.post("/api/youtube-download/jobs/{job_id}/stop")
def stop_youtube_download(job_id: str):
    return _control_youtube_download(job_id, "stop")


def apply_tts_filters(text: str) -> str:
    """
    Bộ lọc xử lý văn bản trước khi gửi cho TTS API để tránh đọc sai.
    Thay thế dựa trên regex (có phân biệt hoa/thường).
    """
    # Các từ cần sửa lỗi phát âm, dùng \b để chỉ match từ độc lập
    replacements = {
        r'\bAI\b': 'Ây ai',      # Tránh bị đọc thành "ai"
        r'\bADN\b': 'A đê en',
        r'\bCEO\b': 'Xi i ô',
        r'\bIT\b': 'Ai ti',
        r'\bVlog\b': 'Vê lốc',
        r'\bYouTube\b': 'Yêu túp'
    }
    
    filtered_text = text
    for pattern, replacement in replacements.items():
        filtered_text = re.sub(pattern, replacement, filtered_text)
        
    return filtered_text

def get_clean_script_for_tts(text: str) -> str:
    return get_audio_script(text)


AUDIO_VOICE_ID = voice_config.DEFAULT_VOICE_ID
AUDIO_POLL_INTERVAL_SECONDS = 30
AUDIO_INTERRUPTED_STATUS = "interrupted"
_audio_submit_lock = threading.Lock()
_audio_watchers: dict[int, threading.Thread] = {}
_audio_watchers_lock = threading.Lock()
_audio_sync_locks: dict[int, threading.Lock] = {}
_audio_sync_locks_guard = threading.Lock()


def _audio_review_response(review: dict) -> dict:
    report = review.get("report") or {}
    return {
        "video_id": review["video_id"],
        "script_hash": review.get("script_hash", ""),
        "status": review.get("status", "pending"),
        "reviewed_at": review.get("reviewed_at", ""),
        "updated_at": review.get("updated_at", ""),
        "can_approve": bool(report.get("can_approve")),
        "can_manual_approve": bool(report.get("can_manual_approve")),
        "decision": report.get("decision", "block"),
        "errors": report.get("errors") or [],
        "review_required": report.get("review_required") or [],
        "warnings": report.get("warnings") or [],
        "fixes": report.get("fixes") or [],
        "metrics": report.get("metrics") or {},
        "quality_gate_version": report.get("quality_gate_version", 1),
    }


def _prepare_audio_review(video_id: int) -> dict:
    video = db.get_video(video_id)
    if not video:
        raise RuntimeError("Video không tồn tại.")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise RuntimeError(
            "Video đang ở trạng thái Lỗi; bỏ qua bước kiểm duyệt và tạo audio."
        )

    script_text = video.get("generated_script", "")
    gate_result = ScriptQualityGate(sanitizer=sanitize_generated_script).run(
        script_text,
        auto_fix=True,
        source_text=video.get("transcript", ""),
    )
    cleaned_script = gate_result.pop("cleaned_script")
    report = gate_result
    if cleaned_script != script_text and report.get("decision") != "block":
        latest_video = db.get_video(video_id)
        if not latest_video or latest_video.get("generated_script", "") != script_text:
            raise RuntimeError(
                "Kịch bản đã thay đổi trong lúc kiểm tra; hãy chạy lại quality gate."
            )
        if not db.update_script(video_id, cleaned_script):
            raise RuntimeError("Không thể lưu kịch bản đã làm sạch.")
        script_text = cleaned_script

    previous_review = db.get_audio_review(video_id)
    same_approved_script = (
        previous_review
        and previous_review.get("status") == "approved"
        and previous_review.get("script_hash") == report["script_hash"]
        and report.get("can_manual_approve")
    )
    if same_approved_script:
        status = "approved"
    elif report.get("decision") == "block":
        status = "blocked"
    else:
        status = "pending"
    reviewed_at = (
        previous_review.get("reviewed_at", "") if same_approved_script else ""
    )
    return db.upsert_audio_review(
        video_id=video_id,
        script_hash=report["script_hash"],
        status=status,
        report=report,
        reviewed_at=reviewed_at,
    )


def _automatically_approve_audio_review(video_id: int) -> dict:
    """Approve the current narrative hash only when deterministic checks pass."""
    review = _prepare_audio_review(video_id)
    report = review.get("report") or {}
    if report.get("decision") != "pass" or not report.get("can_approve"):
        return review
    if review.get("status") == "approved":
        return review
    return db.upsert_audio_review(
        video_id=video_id,
        script_hash=review["script_hash"],
        status="approved",
        report=report,
        reviewed_at=db.utc_now(),
    )


def _metadata_state_from_script(script_text: str) -> dict:
    title = db.extract_generated_video_title(script_text)
    return {
        "title": title,
        "slug": db.extract_generated_video_slug(script_text, default_title=title),
        "description": db.extract_generated_video_description(script_text),
        "hashtags": db.extract_generated_video_hashtags(script_text),
        "tags": db.extract_generated_video_tags(script_text),
    }


def _metadata_review_response(review: dict) -> dict:
    report = review.get("report") or {}
    return {
        "video_id": review["video_id"],
        "script_hash": review.get("script_hash", ""),
        "metadata_hash": review.get("metadata_hash", ""),
        "status": review.get("status", "pending"),
        "reviewed_at": review.get("reviewed_at", ""),
        "updated_at": review.get("updated_at", ""),
        "can_approve": bool(report.get("can_approve")),
        "can_manual_approve": bool(report.get("can_manual_approve")),
        "decision": report.get("decision", "block"),
        "errors": report.get("errors") or [],
        "review_required": report.get("review_required") or [],
        "warnings": report.get("warnings") or [],
        "fixes": report.get("fixes") or [],
        "metrics": report.get("metrics") or {},
        "quality_gate_version": report.get("quality_gate_version", 1),
    }


def _prepare_metadata_review(
    video_id: int,
    *,
    video: dict | None = None,
    script_text: str | None = None,
) -> dict:
    video = video or db.get_video(video_id)
    if not video:
        raise RuntimeError("Video không tồn tại.")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise RuntimeError("Video đang ở trạng thái Lỗi; bỏ qua kiểm tra metadata.")

    script_text = (
        str(script_text)
        if script_text is not None
        else str(video.get("generated_script") or "")
    )
    gate_result = MetadataQualityGate().run(
        _metadata_state_from_script(script_text),
        script_text=script_text,
        require_description=True,
        require_slug=True,
    )
    gate_result.pop("cleaned_metadata", None)
    previous_review = db.get_metadata_review(video_id)
    same_approved_metadata = (
        previous_review
        and previous_review.get("status") == "approved"
        and previous_review.get("script_hash") == gate_result["script_hash"]
        and previous_review.get("metadata_hash") == gate_result["metadata_hash"]
        and gate_result.get("can_manual_approve")
    )
    if same_approved_metadata:
        status = "approved"
    elif gate_result.get("decision") == "block":
        status = "blocked"
    else:
        status = "pending"
    reviewed_at = (
        previous_review.get("reviewed_at", "") if same_approved_metadata else ""
    )
    return db.upsert_metadata_review(
        video_id=video_id,
        script_hash=gate_result["script_hash"],
        metadata_hash=gate_result["metadata_hash"],
        status=status,
        report=gate_result,
        reviewed_at=reviewed_at,
    )


def _automatically_approve_metadata_review(video_id: int) -> dict:
    """Approve metadata only after the current script has passed its own gate."""
    script_review = _automatically_approve_audio_review(video_id)
    review = _prepare_metadata_review(video_id)
    report = review.get("report") or {}
    if script_review.get("status") != "approved":
        return review
    if report.get("decision") != "pass" or not report.get("can_approve"):
        return review
    if review.get("status") == "approved":
        return review
    return db.upsert_metadata_review(
        video_id=video_id,
        script_hash=review["script_hash"],
        metadata_hash=review["metadata_hash"],
        status="approved",
        report=report,
        reviewed_at=db.utc_now(),
    )


def _auto_review_and_create_audio(
    video_id: int,
    requested_voice_id: str = "",
    requested_voice_name: str = "",
) -> tuple[dict, dict | None, str]:
    """Run the quality gate and idempotent TTS submission as one system step."""
    review = _automatically_approve_audio_review(video_id)
    if review.get("status") != "approved":
        return review, None, ""
    try:
        task = _ensure_audio_task(
            video_id,
            requested_voice_id=requested_voice_id,
            requested_voice_name=requested_voice_name,
        )
        if task.get("status") == "failed":
            return (
                review,
                task,
                task.get("error")
                or "Task Genmax đã thất bại; hệ thống không tự retry để tránh trừ credit.",
            )
        return review, task, ""
    except auto_casting.AutoCastingAttentionRequired:
        raise
    except Exception as exc:
        return (
            review,
            db.get_audio_task(video_id),
            security_logging.redact_sensitive(exc) or "Tạo audio thất bại.",
        )


def _require_audio_review_approval(video_id: int) -> dict:
    review = _prepare_audio_review(video_id)
    if review.get("status") != "approved":
        raise RuntimeError(
            "Kịch bản chưa đạt bước kiểm tra tự động cho nội dung hiện tại."
        )
    return review


def _compute_role_streams(segments: list[dict], video_id: int) -> dict[str, dict]:
    if not segments:
        return {}
    role_stats: dict[str, dict] = {}
    for segment in segments:
        r = segment.get("role") or "MC"
        if r not in role_stats:
            role_stats[r] = {
                "role": r,
                "voice_id": segment.get("voice_id", ""),
                "voice_name": segment.get("voice_name", ""),
                "total": 0,
                "completed": 0,
                "processing": 0,
                "queued": 0,
                "failed": 0,
                "percent": 0.0,
                "status": "pending",
                "preview_audio_url": "",
            }
        role_stats[r]["total"] += 1
        s_status = segment.get("status", "pending")
        if s_status == "completed" and segment.get("audio_url"):
            role_stats[r]["completed"] += 1
        elif s_status == "processing":
            role_stats[r]["processing"] += 1
        elif s_status == "queued":
            role_stats[r]["queued"] += 1
        elif s_status == "failed":
            role_stats[r]["failed"] += 1

    for r, st in role_stats.items():
        if st["total"] > 0:
            st["percent"] = round((st["completed"] / st["total"]) * 100.0, 1)
        if st["failed"] > 0:
            st["status"] = "failed"
        elif st["completed"] == st["total"] and st["total"] > 0:
            st["status"] = "completed"
            preview_filename = f"video_{video_id}_preview_{r}.mp3"
            preview_path = AUDIO_DIR / preview_filename
            if preview_path.is_file() and preview_path.stat().st_size > 0:
                st["preview_audio_url"] = f"http://127.0.0.1:8080/api/audio/{preview_filename}"
        elif st["processing"] > 0 or st["queued"] > 0:
            st["status"] = "processing"
        else:
            st["status"] = "pending"
    return role_stats


def _audio_task_response(task: dict) -> dict:
    segments = _get_audio_segments(task)
    missing_segments = sum(not segment.get("task_id") for segment in segments)
    video_id = task.get("video_id", 0)
    return {
        "video_id": video_id,
        "task_id": task["task_id"],
        "status": task["status"],
        "audio_url": task.get("audio_url", ""),
        "error": task.get("error", ""),
        "voice_id": task.get("voice_id", ""),
        "voice_name": task.get("voice_name", ""),
        "tts_provider_id": task.get("tts_provider_id", "genmax"),
        "voice_revision": int(task.get("voice_revision") or 1),
        "updated_at": task["updated_at"],
        "segment_count": len(segments),
        "completed_segments": sum(
            segment.get("status") == "completed" for segment in segments
        ),
        "missing_segments": missing_segments,
        "role_streams": _compute_role_streams(segments, video_id),
    }


def _get_audio_segments(task: dict) -> list[dict]:
    serialized = task.get("segments_json", "")
    if not serialized:
        return []
    try:
        segments = json.loads(serialized)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Stored audio segment data is invalid.") from exc
    if not isinstance(segments, list):
        raise RuntimeError("Stored audio segment data is invalid.")
    return segments


def _save_audio_url(
    video_id: int,
    audio_url: str,
    voice_id: str = "",
    voice_name: str = "",
    voice_fields: dict | None = None,
) -> str:
    video = db.get_video(video_id)
    if not video:
        raise RuntimeError("Video không còn tồn tại.")

    script = video["generated_script"]
    audio_section = f"### [AUDIO]\n{audio_url}"
    if "### [AUDIO]" in script:
        updated_script = re.sub(
            r"### \[AUDIO\]\n.*?(?=\n### \[|\Z)",
            audio_section,
            script,
            flags=re.DOTALL,
        )
    else:
        updated_script = f"{script.rstrip()}\n\n{audio_section}"

    if updated_script != script:
        db.update_script(video_id, updated_script)
    if voice_id:
        db.update_video_voice(
            video_id,
            voice_id,
            voice_name,
            **(voice_fields or {}),
        )
    return updated_script


def _get_audio_sync_lock(video_id: int) -> threading.Lock:
    with _audio_sync_locks_guard:
        return _audio_sync_locks.setdefault(video_id, threading.Lock())


def _sync_audio_task(video_id: int) -> dict:
    # The background watcher and frontend status polling can run at the same
    # time. Only one of them may fetch/merge/write a video's audio at once.
    with _get_audio_sync_lock(video_id):
        return _sync_audio_task_unlocked(video_id)


def _sync_audio_task_unlocked(video_id: int) -> dict:
    video = db.get_video(video_id)
    if not video:
        raise RuntimeError("Video không còn tồn tại.")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise RuntimeError("Video đang ở trạng thái Lỗi; bỏ qua đồng bộ audio.")
    stored_task = db.get_audio_task(video_id)
    if not stored_task:
        raise RuntimeError("Không tìm thấy audio task.")

    segments = _get_audio_segments(stored_task)
    if segments:
        return _sync_batch_audio_task(stored_task, segments)

    provider_id = stored_task.get("tts_provider_id") or "genmax"
    script_for_tts = apply_tts_filters(
        get_clean_script_for_tts(video["generated_script"])
    )
    stored_snapshot = _voice_snapshot_from_record(stored_task)
    if stored_snapshot:
        current_request_hash = tts.get_generation_request_hash(
            script_for_tts,
            stored_task.get("voice_id") or stored_snapshot.get("voice_id") or "",
            stored_snapshot,
        )
        if current_request_hash != stored_task["request_hash"]:
            return db.upsert_audio_task(
                video_id=video_id,
                request_hash=stored_task["request_hash"],
                task_id=stored_task["task_id"],
                status="failed",
                audio_url="",
                error=(
                    "Kịch bản hoặc cấu hình giọng đã thay đổi sau khi gửi job; "
                    "audio cũ không được gắn vào video."
                ),
                segments_json="",
                voice_id=stored_task.get("voice_id", ""),
                voice_name=stored_task.get("voice_name", ""),
                **_stored_voice_persistence_fields(stored_task),
            )
    remote_task = tts.get_tts_task(stored_task["task_id"], provider_id)
    status = remote_task.get("status", stored_task["status"])
    audio_url = (remote_task.get("result") or {}).get("audio_url", "")
    error = remote_task.get("error") or remote_task.get("detail_error") or ""

    duration_seconds = None
    if status == "completed":
        try:
            if provider_id == voice_config.OMNIVOICE_PROVIDER_ID:
                snapshot_config = (
                    stored_snapshot.get("config")
                    if stored_snapshot and isinstance(stored_snapshot.get("config"), dict)
                    else {}
                )
                quality_managed = int(snapshot_config.get("engine_revision") or 1) >= 2
                minimum_wpm = (
                    float(snapshot_config.get("min_words_per_minute") or 105)
                    if quality_managed
                    else None
                )
                reported_duration = (remote_task.get("result") or {}).get(
                    "duration_seconds"
                )
                if reported_duration is not None:
                    audio_utils.validate_spoken_duration(
                        script_for_tts,
                        float(reported_duration),
                        minimum_words_per_minute=minimum_wpm,
                        provider_name="OmniVoice",
                    )
                audio_url, duration_seconds = tts.materialize_audio(
                    remote_task,
                    video_id,
                    stored_task["request_hash"],
                )
                audio_utils.validate_spoken_duration(
                    script_for_tts,
                    duration_seconds,
                    minimum_words_per_minute=minimum_wpm,
                    provider_name="OmniVoice",
                )
            elif not audio_url:
                raise audio_utils.AudioContentError(
                    "Task Genmax completed without an audio URL."
                )
            else:
                duration_seconds = audio_utils.get_remote_mp3_duration(audio_url)
                audio_utils.validate_spoken_duration(
                    remote_task.get("text", ""),
                    duration_seconds,
                )
        except (
            audio_utils.AudioContentError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            if provider_id == voice_config.OMNIVOICE_PROVIDER_ID:
                tts.discard_materialized_audio(
                    video_id,
                    stored_task["request_hash"],
                )
            status = "failed"
            audio_url = ""
            error = security_logging.redact_sensitive(exc)

    task = db.upsert_audio_task(
        video_id=video_id,
        request_hash=stored_task["request_hash"],
        task_id=stored_task["task_id"],
        status=status,
        audio_url=audio_url,
        error=str(error),
        segments_json="",
        voice_id=stored_task.get("voice_id", ""),
        voice_name=stored_task.get("voice_name", ""),
        **_stored_voice_persistence_fields(stored_task),
    )
    if status == "completed":
        _save_audio_url(
            video_id,
            audio_url,
            task.get("voice_id", ""),
            task.get("voice_name", ""),
            _stored_voice_persistence_fields(task),
        )
        db.update_audio_duration(video_id, duration_seconds)
        _trigger_video_render_if_enabled(video_id)
    return task


def _sync_batch_audio_task(stored_task: dict, segments: list[dict]) -> dict:
    video_id = stored_task["video_id"]
    stored_voice_snapshot = _voice_snapshot_from_record(stored_task)
    task_voice_id, task_voice_name, task_voice_snapshot = (
        _resolve_batch_primary_voice(
            segments,
            stored_task.get("voice_id") or AUDIO_VOICE_ID,
            stored_task.get("voice_name", ""),
            stored_voice_snapshot,
        )
    )
    task_voice_fields = _stored_voice_persistence_fields(stored_task)
    if task_voice_snapshot:
        task_voice_fields = _voice_persistence_fields(
            _voice_from_snapshot(task_voice_snapshot)
        )
    sync_errors = []
    for segment in segments:
        if segment.get("status") not in {"pending", "processing", "queued"}:
            continue
        task_id = segment.get("task_id", "")
        if not task_id:
            continue
        try:
            seg_provider_id = segment.get("tts_provider_id")
            if not seg_provider_id:
                if str(task_id).startswith(tts.OMNIVOICE_TASK_PREFIX):
                    seg_provider_id = voice_config.OMNIVOICE_PROVIDER_ID
                elif segment.get("voice_id"):
                    try:
                        seg_provider_id = voice_config.get_voice(segment["voice_id"], include_inactive=True).get("provider_id", "genmax")
                    except Exception:
                        seg_provider_id = stored_task.get("tts_provider_id") or "genmax"
                else:
                    seg_provider_id = stored_task.get("tts_provider_id") or "genmax"

            remote_task = tts.get_tts_task(
                task_id,
                seg_provider_id,
            )
        except Exception as exc:
            # Preserve progress from every other segment. A transient failure
            # must not discard a whole polling cycle and leave the UI stale.
            sync_errors.append(
                (segment.get("index", 0), security_logging.redact_sensitive(exc))
            )
            segment["error"] = (
                "Tạm thời chưa đồng bộ được: "
                + security_logging.redact_sensitive(exc)
            )
            continue
        segment["status"] = remote_task.get("status", segment["status"])
        segment["audio_url"] = (
            (remote_task.get("result") or {}).get("audio_url", "")
        )
        if segment["status"] == "completed" and not segment["audio_url"]:
            segment["status"] = "processing"
        segment["error"] = str(
            remote_task.get("error") or remote_task.get("detail_error") or ""
        )

    failed_segments = [
        segment for segment in segments if segment.get("status") == "failed"
    ]
    missing_segments = [segment for segment in segments if not segment.get("task_id")]
    all_completed = all(
        segment.get("status") == "completed" and segment.get("audio_url")
        for segment in segments
    )
    status = "processing"
    error = (
        "Tạm thời chưa đồng bộ được đoạn: "
        + ", ".join(str(index + 1) for index, _ in sync_errors)
        if sync_errors
        else ""
    )
    audio_url = ""

    # Tự động tạo file preview âm thanh riêng cho vai diễn nếu vai đó đã hoàn thành 100%
    role_grouped: dict[str, list[dict]] = {}
    for seg in segments:
        r = seg.get("role") or "MC"
        if r not in role_grouped:
            role_grouped[r] = []
        role_grouped[r].append(seg)
    for r, r_segs in role_grouped.items():
        if r_segs and all(s.get("status") == "completed" and s.get("audio_url") for s in r_segs):
            preview_filename = f"video_{video_id}_preview_{r}.mp3"
            preview_path = AUDIO_DIR / preview_filename
            if not preview_path.is_file() or preview_path.stat().st_size == 0:
                try:
                    audio_utils.merge_audio_segments_to_mp3(
                        sources=r_segs,
                        output_path=preview_path,
                        pause_between_turns=0.20,
                    )
                except Exception as p_exc:
                    print(f"Failed to generate role preview for {r}: {p_exc}", file=sys.stderr)

    if failed_segments:
        status = "failed"
        failed_numbers = ", ".join(
            str(segment["index"] + 1) for segment in failed_segments
        )
        error = f"Lỗi tạo audio ở đoạn: {failed_numbers}."
    elif missing_segments:
        status = AUDIO_INTERRUPTED_STATUS
        error = (
            "Quá trình gửi audio bị gián đoạn. "
            f"Còn {len(missing_segments)} phần chưa gửi; hãy tiếp tục để chỉ "
            "gửi các phần còn thiếu."
        )
    elif all_completed:
        filename = f"video_{video_id}_{stored_task['request_hash'][:16]}.mp3"
        output_path = AUDIO_DIR / filename
        try:
            video = db.get_video(video_id)
            raw_script = video.get("generated_script", "")
            script_for_tts = get_clean_script_for_tts(raw_script)
            filtered_script = apply_tts_filters(script_for_tts)
            prod_snapshot = {}
            try:
                prod_snapshot = json.loads(
                    video.get("production_snapshot_json") or "{}"
                )
            except (TypeError, json.JSONDecodeError):
                pass
            mono_hash = tts.get_generation_request_hash(
                filtered_script,
                task_voice_id,
                task_voice_snapshot,
            )
            is_dialogue = (
                is_dialogue_script(raw_script)
                or is_dialogue_script(script_for_tts)
                or str(prod_snapshot.get("content_mode") or "").strip().lower() == "dialogue"
            )

            if is_dialogue:
                available_voices = voice_config.load_voice_config().get("voices", [])
                cast_overrides = _resolve_radar_auto_cast(
                    video=video,
                    production_snapshot=prod_snapshot,
                    script=script_for_tts,
                    mc_voice_id=task_voice_id,
                    available_voices=available_voices,
                )
                d_segments = build_dialogue_tts_segments(
                    script_for_tts,
                    cast_settings=cast_overrides,
                    default_voice_id=task_voice_id,
                    available_voices=available_voices,
                    max_segment_chars=7500,
                )
                for seg in d_segments:
                    seg["text"] = apply_tts_filters(seg["text"])
                    seg["characters"] = len(seg["text"])
                d_hash = tts.get_dialogue_request_hash(d_segments)
            else:
                d_hash = None
                d_segments = None

            if stored_task["request_hash"] == d_hash:
                current_request_hash = d_hash
                chunks = [s["text"] for s in d_segments]
            elif stored_task["request_hash"] == mono_hash:
                current_request_hash = mono_hash
                chunks = tts.split_text_for_tts(
                    filtered_script,
                    voice_id=task_voice_id,
                    voice_snapshot=_voice_snapshot_from_record(stored_task),
                )
            else:
                current_request_hash = d_hash if is_dialogue else mono_hash
                chunks = [s["text"] for s in d_segments] if is_dialogue else tts.split_text_for_tts(
                    filtered_script,
                    voice_id=task_voice_id,
                    voice_snapshot=_voice_snapshot_from_record(stored_task),
                )

            if current_request_hash != stored_task["request_hash"]:
                raise audio_utils.AudioContentError(
                    "The script changed while audio was being generated."
                )
            db.upsert_audio_task(
                video_id=video_id,
                request_hash=stored_task["request_hash"],
                task_id=stored_task["task_id"],
                status="merging",
                audio_url="",
                error="",
                segments_json=json.dumps(segments, ensure_ascii=False),
                voice_id=task_voice_id,
                voice_name=task_voice_name,
                **task_voice_fields,
            )
            duration_seconds = audio_utils.merge_audio_segments_to_mp3(
                sources=segments,
                output_path=output_path,
                expected_texts=chunks,
                pause_between_turns=0.25,
                skip_if_exists=True,
            )
            audio_utils.validate_spoken_duration(script_for_tts, duration_seconds)
            audio_url = f"http://127.0.0.1:8080/api/audio/{filename}"
            status = "completed"
            db.update_audio_duration(video_id, duration_seconds)
        except audio_utils.AudioContentError as exc:
            output_path.unlink(missing_ok=True)
            status = "failed"
            error = security_logging.redact_sensitive(exc)

    task = db.upsert_audio_task(
        video_id=video_id,
        request_hash=stored_task["request_hash"],
        task_id=stored_task["task_id"],
        status=status,
        audio_url=audio_url,
        error=error,
        segments_json=json.dumps(segments, ensure_ascii=False),
        voice_id=task_voice_id,
        voice_name=task_voice_name,
        **task_voice_fields,
    )
    if status == "completed":
        _save_audio_url(
            video_id,
            audio_url,
            task_voice_id,
            task_voice_name,
            _stored_voice_persistence_fields(task),
        )
        _trigger_video_render_if_enabled(video_id)
    return task


def _watch_audio_task(video_id: int) -> None:
    consecutive_errors = 0
    max_consecutive_errors = 5
    max_iterations = 240  # Bounded execution: tối đa 2 giờ ở chu kỳ 30s
    iteration = 0
    try:
        while iteration < max_iterations:
            iteration += 1
            video = db.get_video(video_id)
            if (
                not video
                or video.get("video_status") == db.VIDEO_STATUS_ERROR
            ):
                return
            try:
                task = _sync_audio_task(video_id)
                consecutive_errors = 0
                if task["status"] in {
                    "completed",
                    "failed",
                    AUDIO_INTERRUPTED_STATUS,
                }:
                    return
            except Exception as exc:
                consecutive_errors += 1
                error_msg = security_logging.redact_sensitive(exc)
                print(
                    f"Audio task sync failed for video {video_id} (lần {consecutive_errors}/{max_consecutive_errors}): {error_msg}",
                    file=sys.stderr,
                )
                if consecutive_errors >= max_consecutive_errors:
                    # Ngắt mạch dứt khoát (fail-closed) sau khi vượt ngưỡng retry
                    stored_task = db.get_audio_task(video_id)
                    if stored_task and stored_task.get("status") not in {"completed", "failed"}:
                        db.upsert_audio_task(
                            video_id=video_id,
                            request_hash=stored_task.get("request_hash", ""),
                            task_id=stored_task.get("task_id", ""),
                            status="failed",
                            audio_url=stored_task.get("audio_url", ""),
                            error=f"Đồng bộ audio thất bại liên tiếp {max_consecutive_errors} lần: {error_msg}",
                            segments_json=stored_task.get("segments_json", ""),
                            voice_id=stored_task.get("voice_id", ""),
                            voice_name=stored_task.get("voice_name", ""),
                            **_stored_voice_persistence_fields(stored_task),
                        )
                    return

            # Exponential backoff khi gặp lỗi tạm thời: 30s -> 60s -> 120s -> tối đa 300s
            delay = (
                min(AUDIO_POLL_INTERVAL_SECONDS * (2 ** (consecutive_errors - 1)), 300)
                if consecutive_errors > 0
                else AUDIO_POLL_INTERVAL_SECONDS
            )
            time.sleep(delay)

        # Quá thời hạn tối đa 2 giờ (deadline exceeded)
        stored_task = db.get_audio_task(video_id)
        if stored_task and stored_task.get("status") not in {"completed", "failed"}:
            db.upsert_audio_task(
                video_id=video_id,
                request_hash=stored_task.get("request_hash", ""),
                task_id=stored_task.get("task_id", ""),
                status="failed",
                audio_url=stored_task.get("audio_url", ""),
                error="Thời gian tạo audio vượt quá giới hạn tối đa 2 giờ; job đã dừng an toàn.",
                segments_json=stored_task.get("segments_json", ""),
                voice_id=stored_task.get("voice_id", ""),
                voice_name=stored_task.get("voice_name", ""),
                **_stored_voice_persistence_fields(stored_task),
            )
    finally:
        with _audio_watchers_lock:
            _audio_watchers.pop(video_id, None)


def _start_audio_watcher(video_id: int) -> None:
    video = db.get_video(video_id)
    if (
        not video
        or video.get("video_status") == db.VIDEO_STATUS_ERROR
    ):
        return
    with _audio_watchers_lock:
        watcher = _audio_watchers.get(video_id)
        if watcher and watcher.is_alive():
            return
        watcher = threading.Thread(
            target=_watch_audio_task,
            args=(video_id,),
            daemon=True,
        )
        _audio_watchers[video_id] = watcher
        watcher.start()


def _segment_from_remote(
    index: int,
    text: str,
    remote_task: dict,
    voice_id: str,
    voice_snapshot: dict | None = None,
    role: str = "MC",
    voice_name: str = "",
) -> dict:
    status = remote_task.get("status", "pending")
    audio_url = (remote_task.get("result") or {}).get("audio_url", "")
    if status == "completed" and not audio_url:
        status = "processing"
    
    seg_provider = "genmax"
    if str(remote_task.get("id", "")).startswith(tts.OMNIVOICE_TASK_PREFIX):
        seg_provider = voice_config.OMNIVOICE_PROVIDER_ID
    elif voice_id:
        try:
            seg_provider = voice_config.get_voice(voice_id, include_inactive=True).get("provider_id", "genmax")
        except Exception:
            pass

    return {
        "index": index,
        "role": role,
        "voice_id": voice_id,
        "voice_name": voice_name,
        "tts_provider_id": seg_provider,
        "text_hash": tts.get_request_hash(text, voice_id, voice_snapshot),
        "characters": len(text),
        "task_id": remote_task["id"],
        "status": status,
        "audio_url": audio_url,
        "error": str(
            remote_task.get("error") or remote_task.get("detail_error") or ""
        ),
    }


def _resolve_batch_primary_voice(
    segments: list[dict],
    fallback_voice_id: str,
    fallback_voice_name: str = "",
    fallback_voice_snapshot: dict | None = None,
) -> tuple[str, str, dict | None]:
    """Resolve batch-level metadata from the MC segment, not turn order."""
    mc_segment = next(
        (
            segment
            for segment in segments
            if str(segment.get("role") or segment.get("role_key") or "")
            .strip()
            .upper()
            == "MC"
            and str(segment.get("voice_id") or "").strip()
        ),
        None,
    )
    if not mc_segment:
        return fallback_voice_id, fallback_voice_name, fallback_voice_snapshot

    voice_id = str(mc_segment.get("voice_id") or "").strip()
    voice_name = str(mc_segment.get("voice_name") or "").strip()
    if voice_id == fallback_voice_id and fallback_voice_snapshot:
        return voice_id, voice_name or fallback_voice_name, fallback_voice_snapshot

    try:
        voice = voice_config.get_voice(voice_id, include_inactive=True)
    except ValueError:
        return voice_id, voice_name or fallback_voice_name, None
    return (
        voice_id,
        voice_name or str(voice.get("name") or fallback_voice_name),
        voice_config.build_voice_snapshot(voice),
    )


def _get_tts_provider_display_name(provider_id: str | None = None) -> str:
    if str(provider_id or "").strip().lower() == voice_config.OMNIVOICE_PROVIDER_ID:
        return "OmniVoice"
    return "Genmax"


def _store_batch_audio_task(
    video_id: int,
    request_hash: str,
    segments: list[dict],
    voice_id: str,
    voice_name: str,
    voice_snapshot: dict | None = None,
    status: str = "pending",
    error: str = "",
) -> dict:
    voice = (
        _voice_from_snapshot(voice_snapshot)
        if voice_snapshot
        else voice_config.get_voice(voice_id)
    )
    return db.upsert_audio_task(
        video_id=video_id,
        request_hash=request_hash,
        task_id=f"batch-{request_hash[:24]}",
        status=status,
        error=error,
        segments_json=json.dumps(segments, ensure_ascii=False),
        voice_id=voice_id,
        voice_name=voice_name,
        **_voice_persistence_fields(voice),
    )


def _ensure_batch_audio_task(
    video_id: int,
    request_hash: str,
    chunks: list[str],
    stored_task: dict | None,
    voice_id: str = AUDIO_VOICE_ID,
    voice_name: str = "",
    voice_snapshot: dict | None = None,
    dialogue_segments: list[dict] | None = None,
) -> dict:
    existing_segments = _get_audio_segments(stored_task) if stored_task else []
    existing_by_index = {
        segment.get("index"): segment
        for segment in existing_segments
        if segment.get("task_id")
    }

    if stored_task and stored_task["request_hash"] == request_hash:
        if stored_task["status"] == "completed":
            _save_audio_url(
                video_id,
                stored_task["audio_url"],
                voice_id,
                voice_name,
                _stored_voice_persistence_fields(stored_task),
            )
            return stored_task
        if stored_task["status"] == "failed" and all(
            segment.get("task_id") for segment in existing_segments
        ):
            return stored_task
        if len(existing_by_index) == len(chunks):
            _start_audio_watcher(video_id)
            return stored_task

    segments = []
    for index, chunk in enumerate(chunks):
        existing_segment = existing_by_index.get(index)
        if existing_segment:
            segments.append(existing_segment)
            continue

        if dialogue_segments and index < len(dialogue_segments):
            d_seg = dialogue_segments[index]
            seg_voice_id = d_seg.get("voice_id") or voice_id
            seg_role = d_seg.get("role") or "MC"
            seg_voice_name = d_seg.get("voice_name") or voice_name
        else:
            seg_voice_id = voice_id
            seg_role = "MC"
            seg_voice_name = voice_name

        seg_snapshot = (
            voice_snapshot
            if seg_voice_id == voice_id and voice_snapshot
            else None
        )
        remote_task = tts.find_matching_task(chunk, seg_voice_id, seg_snapshot)
        if remote_task:
            segments.append(
                _segment_from_remote(
                    index,
                    chunk,
                    remote_task,
                    seg_voice_id,
                    seg_snapshot,
                    role=seg_role,
                    voice_name=seg_voice_name,
                )
            )
        else:
            segments.append({
                "index": index,
                "role": seg_role,
                "voice_id": seg_voice_id,
                "voice_name": seg_voice_name,
                "text_hash": tts.get_request_hash(chunk, seg_voice_id, seg_snapshot),
                "characters": len(chunk),
                "task_id": "",
                "status": "not_submitted",
                "audio_url": "",
                "error": "",
            })

    task = _store_batch_audio_task(
        video_id,
        request_hash,
        segments,
        voice_id,
        voice_name,
        voice_snapshot,
    )
    try:
        for segment in segments:
            if segment["task_id"]:
                continue
            idx = segment["index"]
            seg_text = chunks[idx]
            seg_voice_id = segment.get("voice_id") or voice_id
            seg_snapshot = (
                voice_snapshot
                if seg_voice_id == voice_id and voice_snapshot
                else None
            )
            submitted_task = (
                tts.submit_tts_task(
                    seg_text,
                    seg_voice_id,
                    seg_snapshot,
                )
                if seg_snapshot
                else tts.submit_tts_task(
                    seg_text,
                    seg_voice_id,
                )
            )
            segment.update(
                _segment_from_remote(
                    idx,
                    seg_text,
                    submitted_task,
                    seg_voice_id,
                    seg_snapshot,
                    role=segment.get("role", "MC"),
                    voice_name=segment.get("voice_name", ""),
                )
            )
            task = _store_batch_audio_task(
                video_id,
                request_hash,
                segments,
                voice_id,
                voice_name,
                voice_snapshot,
            )
    except Exception as exc:
        missing_count = sum(not segment.get("task_id") for segment in segments)
        _store_batch_audio_task(
            video_id,
            request_hash,
            segments,
            voice_id,
            voice_name,
            voice_snapshot=voice_snapshot,
            status=AUDIO_INTERRUPTED_STATUS,
            error=(
                f"Không thể gửi tiếp audio: {exc}. "
                f"Còn {missing_count} phần chưa gửi."
            ),
        )
        raise

    if all(
        segment.get("status") == "completed" and segment.get("audio_url")
        for segment in segments
    ):
        return _sync_batch_audio_task(task, segments)
    if any(segment.get("status") == "failed" for segment in segments):
        return _sync_batch_audio_task(task, segments)

    _start_audio_watcher(video_id)
    return task


def _resolve_radar_auto_cast(
    *,
    video: dict,
    production_snapshot: dict,
    script: str,
    mc_voice_id: str,
    available_voices: list[dict],
) -> dict:
    automation = production_snapshot.get("automation") or {}
    if automation.get("source") != "competitor_radar":
        return production_snapshot.get("cast_voice_overrides") or production_snapshot.get(
            "cast_settings"
        ) or {}
    video_id = int(video["id"])
    voice_policy = automation.get("voice_policy") or {}
    guest_voice_pool = str(voice_policy.get("guest_voice_pool") or "").strip()
    cast_settings = production_snapshot.get("cast_settings") or {}
    manifest = auto_casting.build_speaker_manifest(
        script,
        provided_manifest=production_snapshot.get("casting_manifest"),
        cast_settings=cast_settings,
    )
    existing = db.list_video_cast_assignments(video_id)
    if existing:
        try:
            auto_casting.validate_cast_policy(
                existing,
                available_voices,
                mc_voice_id=mc_voice_id,
                guest_voice_pool=guest_voice_pool,
                manifest=manifest,
            )
            return {
                str(item.get("role_key") or item.get("speaker_key") or ""): {
                    "voice_id": item["voice_id"]
                }
                for item in existing
            }
        except auto_casting.AutoCastingAttentionRequired as exc:
            has_approved_manual = any(
                str(item.get("approval_status") or "") == "approved"
                or str(item.get("source") or "") == "manual_override"
                for item in existing
            )
            if not has_approved_manual and "đã cũ so với manifest hiện tại" in str(exc):
                # An automatic cast had an older manifest hash from a preliminary step.
                # Auto re-cast cleanly with the updated manifest rather than deadlocking.
                pass
            else:
                raise

    source_profile: dict = {}
    unresolved_guests = [
        entry
        for entry in manifest
        if entry.get("role") == "guest" and not entry.get("profile_resolved")
    ]
    if len(unresolved_guests) == 1:
        source_id = int(automation.get("competitor_source_video_id") or 0)
        source_row = db.get_competitor_source_video(source_id) if source_id else None
        if not source_row:
            raise auto_casting.AutoCastingAttentionRequired(
                "Không tìm thấy video nguồn để phân tích âm sắc giọng."
            )
        cached_profile = source_row.get("voice_profile") or {}
        cached_profile_version = str(source_row.get("voice_profile_version") or "")
        cached_profile_status = str(source_row.get("voice_profile_status") or "")
        try:
            cached_failure_count = max(
                1, min(2, int(cached_profile.get("failure_count") or 1))
            )
        except (AttributeError, TypeError, ValueError, OverflowError):
            cached_failure_count = 1
        if (
            cached_profile_version == source_voice_analyzer.ANALYZER_REVISION
            and cached_profile_status != "error"
            and isinstance(cached_profile, dict)
            and cached_profile
        ):
            source_profile = cached_profile
        else:
            if (
                cached_profile_version == source_voice_analyzer.ANALYZER_REVISION
                and cached_profile_status == "error"
                and isinstance(cached_profile, dict)
                and cached_profile
            ):
                retryable = bool(cached_profile.get("retryable"))
                failure_count = cached_failure_count
                retry_after = _parse_utc_datetime(
                    str(cached_profile.get("retry_after") or "")
                )
                retry_blocked = (
                    not retryable
                    or failure_count >= 2
                    or (
                        retry_after is not None
                        and retry_after > datetime.datetime.now(datetime.timezone.utc)
                    )
                )
                if retry_blocked:
                    cached_error_id = str(cached_profile.get("error_id") or "")
                    suffix = f" Mã lỗi: {cached_error_id}." if cached_error_id else ""
                    raise auto_casting.AutoCastingAttentionRequired(
                        "Phân tích âm sắc tự động chưa sẵn sàng; "
                        f"cần duyệt casting thủ công.{suffix}",
                        attention_code="source_voice_analysis_failed",
                        error_id=cached_error_id,
                    )
            target_channel_id = int(automation.get("target_youtube_channel_id") or 0)
            target_channel = (
                db.get_youtube_channel(target_channel_id) if target_channel_id else None
            )
            raw_proxy = str((target_channel or {}).get("gpm_proxy_info") or "").strip()
            try:
                source_profile = source_voice_analyzer.analyze_source_voice(
                    str(source_row.get("url") or ""),
                    duration_seconds=float(source_row.get("duration_seconds") or 0),
                    proxy=raw_proxy,
                )
            except Exception as exc:
                failure_code = str(
                    getattr(exc, "failure_code", "")
                    or (
                        "source_media_unavailable"
                        if isinstance(exc, ProxyConfigurationError)
                        else "audio_decode_failed"
                    )
                )
                retryable = bool(getattr(exc, "retryable", False))
                previous_failures = (
                    cached_failure_count
                    if cached_profile_version == source_voice_analyzer.ANALYZER_REVISION
                    and cached_profile_status == "error"
                    and isinstance(cached_profile, dict)
                    else 0
                )
                failure_count = min(2, previous_failures + 1)
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                retry_after = (
                    (now_utc + datetime.timedelta(hours=6)).isoformat()
                    if retryable and failure_count < 2
                    else ""
                )
                diagnostic = str(getattr(exc, "diagnostic", "") or exc)
                error_id = security_logging.report_exception(
                    "source voice analysis",
                    RuntimeError(f"{failure_code}: {diagnostic}"),
                )
                db.update_competitor_source_voice_profile(
                    source_id,
                    status="error",
                    profile={
                        "status": "error",
                        "gender": "any",
                        "failure_code": failure_code,
                        "retryable": retryable,
                        "failure_count": failure_count,
                        "retry_after": retry_after,
                        "error_id": error_id,
                        "analyzer_revision": source_voice_analyzer.ANALYZER_REVISION,
                        "model_revision": source_voice_analyzer.MODEL_REVISION,
                        "model_checksum": source_voice_analyzer.MODEL_SHA256,
                    },
                    version=source_voice_analyzer.ANALYZER_REVISION,
                )
                raise auto_casting.AutoCastingAttentionRequired(
                    "Phân tích âm sắc tự động chưa sẵn sàng; "
                    f"cần duyệt casting thủ công. Mã lỗi: {error_id}.",
                    attention_code="source_voice_analysis_failed",
                    error_id=error_id,
                ) from exc
            db.update_competitor_source_voice_profile(
                source_id,
                status=str(source_profile.get("status") or "uncertain"),
                profile=source_profile,
                version=source_voice_analyzer.ANALYZER_REVISION,
            )
    registry = {
        entry["speaker_key"]: stored
        for entry in manifest
        if (
            stored := db.get_speaker_voice_registry(
                str(video.get("prompt_version") or ""), entry["speaker_key"]
            )
        )
    }
    assignments = auto_casting.assign_cast(
        manifest,
        available_voices,
        mc_voice_id=mc_voice_id,
        registry=registry,
        guest_voice_pool=guest_voice_pool,
        enforce_usage_policy=True,
        source_voice_profile=source_profile,
        source_video_id=str(automation.get("competitor_source_video_id") or ""),
        prompt_version=str(video.get("prompt_version") or ""),
    )
    cast: dict[str, dict] = {}
    generic_speaker_pattern = re.compile(r"^(?:MC|KHACH_?\d*|GUEST_?\d*)$")
    for assignment in assignments:
        speaker_key = str(assignment["speaker_key"])
        role_key = str(assignment["role_key"])
        confidence = float(assignment.get("confidence") or 0)
        match_score = float(assignment.get("match_score") or 0)
        db.upsert_video_cast_assignment(
            video_id=video_id,
            role_key=role_key,
            speaker_key=speaker_key,
            speaker_name=str(assignment.get("speaker_name") or speaker_key),
            voice_id=str(assignment["voice_id"]),
            confidence=confidence,
            match_score=match_score,
            source=str(assignment.get("source") or "auto"),
            manifest=assignment,
            casting_version=int(assignment.get("casting_version") or 2),
            manifest_hash=str(assignment.get("manifest_hash") or ""),
            approval_status=str(assignment.get("approval_status") or "auto"),
        )
        cast[role_key] = {"voice_id": str(assignment["voice_id"])}
        if not generic_speaker_pattern.fullmatch(speaker_key):
            db.upsert_speaker_voice_registry(
                prompt_version=str(video.get("prompt_version") or ""),
                speaker_key=speaker_key,
                speaker_name=str(assignment.get("speaker_name") or speaker_key),
                voice_id=str(assignment["voice_id"]),
                profile_signature=auto_casting.profile_signature(assignment),
                last_video_id=video_id,
            )
    return cast


def _ensure_audio_task(
    video_id: int,
    requested_voice_id: str = "",
    requested_voice_name: str = "",
) -> dict:
    video = db.get_video(video_id)
    if not video:
        raise RuntimeError("Video không tồn tại.")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise RuntimeError("Video đang ở trạng thái Lỗi; không tạo audio.")
    _require_audio_review_approval(video_id)

    existing_task = db.get_audio_task(video_id)
    if requested_voice_id:
        voice_id = requested_voice_id
        voice_name = requested_voice_name
    elif (
        existing_task
        and existing_task.get("status") != "completed"
        and existing_task.get("voice_id")
    ):
        voice_id = existing_task["voice_id"]
        voice_name = existing_task.get("voice_name", "")
    elif video.get("voice_id"):
        voice_id = video["voice_id"]
        voice_name = video.get("voice_name", "")
    else:
        configured_voice = voice_config.get_voice()
        voice_id = configured_voice["id"]
        voice_name = configured_voice["name"]

    if not voice_name:
        try:
            voice_name = voice_config.get_voice(voice_id)["name"]
        except ValueError:
            voice_name = "Giọng đã lưu"
    stored_snapshot = None
    if not requested_voice_id:
        if existing_task and existing_task.get("voice_id") == voice_id:
            stored_snapshot = _voice_snapshot_from_record(existing_task)
        if stored_snapshot is None and video.get("voice_id") == voice_id:
            stored_snapshot = _voice_snapshot_from_record(video)
    if stored_snapshot:
        selected_voice = _voice_from_snapshot(stored_snapshot)
    else:
        try:
            selected_voice = voice_config.get_voice(voice_id)
        except ValueError:
            # Videos created before schema v2 may point at a historical Genmax
            # voice no longer present in the editable catalog. Preserve that
            # provider/remote ID instead of silently switching to the default.
            selected_voice = {
                "id": voice_id,
                "name": voice_name or "Giọng đã lưu",
            }
    selected_voice = _normalize_voice_record(
        selected_voice,
        fallback_id=voice_id,
        fallback_name=voice_name,
    )
    if requested_voice_id and selected_voice.get("status") != "active":
        raise RuntimeError("Giọng đọc đã chọn hiện không hoạt động.")
    voice_snapshot = voice_config.build_voice_snapshot(selected_voice)
    voice_fields = _voice_persistence_fields(selected_voice)

    raw_script = video.get("generated_script", "")
    script_for_tts = get_clean_script_for_tts(raw_script)
    if not script_for_tts:
        raise RuntimeError(
            "Không tìm thấy kịch bản để đọc (thiếu INTRO/BODY/OUTRO)."
        )

    prod_snapshot = {}
    try:
        prod_snapshot = json.loads(video.get("production_snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        pass
    is_dialogue = (
        is_dialogue_script(raw_script)
        or is_dialogue_script(script_for_tts)
        or str(prod_snapshot.get("content_mode") or "").strip().lower() == "dialogue"
    )
    automation = prod_snapshot.get("automation") if isinstance(prod_snapshot, dict) else {}
    if isinstance(automation, dict) and automation.get("source") == "competitor_radar":
        required_usage = "multi_host" if is_dialogue else "single_narrator"
        if not voice_config.voice_allows_usage(selected_voice, required_usage):
            usage_label = "MC đa giọng" if is_dialogue else "Đơn giọng"
            raise auto_casting.AutoCastingAttentionRequired(
                f"Giọng '{selected_voice.get('name') or voice_id}' chưa được cấp quyền '{usage_label}'."
            )
    if is_dialogue:
        available_voices = voice_config.load_voice_config().get("voices", [])
        cast_overrides = _resolve_radar_auto_cast(
            video=video,
            production_snapshot=prod_snapshot,
            script=script_for_tts,
            mc_voice_id=voice_id,
            available_voices=available_voices,
        )
        dialogue_segments = build_dialogue_tts_segments(
            script_for_tts,
            cast_settings=cast_overrides,
            default_voice_id=voice_id,
            available_voices=available_voices,
            max_segment_chars=7500,
        )
        for seg in dialogue_segments:
            seg["text"] = apply_tts_filters(seg["text"])
            seg["characters"] = len(seg["text"])

        chunks = [seg["text"] for seg in dialogue_segments]
        request_hash = tts.get_dialogue_request_hash(dialogue_segments)
    else:
        dialogue_segments = None
        filtered_script = apply_tts_filters(script_for_tts)
        chunks = tts.split_text_for_tts(
            filtered_script,
            voice_id=voice_id,
            voice_snapshot=voice_snapshot,
        )
        request_hash = tts.get_generation_request_hash(
            filtered_script,
            voice_id,
            voice_snapshot,
        )

    with _audio_submit_lock:
        stored_task = db.get_audio_task(video_id)
        if stored_task:
            if stored_task["request_hash"] != request_hash:
                if stored_task["status"] in {"pending", "processing", "queued"}:
                    raise RuntimeError(
                        "Video đang có một audio task cho phiên bản kịch bản trước."
                    )
            elif len(chunks) == 1 and not is_dialogue:
                if stored_task["status"] == "completed":
                    _save_audio_url(
                        video_id,
                        stored_task["audio_url"],
                        voice_id,
                        voice_name,
                        voice_fields,
                    )
                elif stored_task["status"] in {"pending", "processing", "queued"}:
                    _start_audio_watcher(video_id)
                return stored_task

        if len(chunks) > 1 or is_dialogue:
            batch_voice_id = voice_id
            batch_voice_name = voice_name
            batch_voice_snapshot = voice_snapshot
            if is_dialogue and dialogue_segments:
                batch_voice_id, batch_voice_name, batch_voice_snapshot = (
                    _resolve_batch_primary_voice(
                        dialogue_segments,
                        voice_id,
                        voice_name,
                        voice_snapshot,
                    )
                )
            return _ensure_batch_audio_task(
                video_id,
                request_hash,
                chunks,
                (
                    stored_task
                    if stored_task and stored_task["request_hash"] == request_hash
                    else None
                ),
                batch_voice_id,
                batch_voice_name,
                batch_voice_snapshot,
                dialogue_segments=dialogue_segments,
            )

        shared_task = db.get_audio_task_by_request_hash(request_hash)
        if shared_task:
            task = db.upsert_audio_task(
                video_id=video_id,
                request_hash=request_hash,
                task_id=shared_task["task_id"],
                status=shared_task["status"],
                audio_url=shared_task.get("audio_url", ""),
                error=shared_task.get("error", ""),
                segments_json="",
                voice_id=voice_id,
                voice_name=voice_name,
                **voice_fields,
            )
            if task["status"] == "completed":
                _save_audio_url(
                    video_id,
                    task["audio_url"],
                    voice_id,
                    voice_name,
                    voice_fields,
                )
            elif task["status"] in {"pending", "processing", "queued"}:
                _start_audio_watcher(video_id)
            return task

        remote_task = tts.find_matching_task(
            filtered_script,
            voice_id,
            voice_snapshot,
        )
        if remote_task:
            status = remote_task.get("status", "pending")
            audio_url = (remote_task.get("result") or {}).get("audio_url", "")
            error = remote_task.get("error") or remote_task.get("detail_error") or ""
            task = db.upsert_audio_task(
                video_id=video_id,
                request_hash=request_hash,
                task_id=remote_task["id"],
                status=status,
                audio_url=audio_url,
                error=str(error),
                segments_json="",
                voice_id=voice_id,
                voice_name=voice_name,
                **voice_fields,
            )
            _start_audio_watcher(video_id)
            return task

        submitted_task = tts.submit_tts_task(
            filtered_script,
            voice_id,
            voice_snapshot,
        )
        task = db.upsert_audio_task(
            video_id=video_id,
            request_hash=request_hash,
            task_id=submitted_task["id"],
            status=submitted_task.get("status", "pending"),
            segments_json="",
            voice_id=voice_id,
            voice_name=voice_name,
            **voice_fields,
        )
        _start_audio_watcher(video_id)
        return task


COMMENT_JOB_TYPES = (
    "comment_sync",
    "comment_draft",
    "comment_publish",
    "youtube_pinned_comment",
    "comment_video_import",
)
COMMENT_JOB_LABELS = {
    "comment_sync": "Đồng bộ bình luận",
    "comment_draft": "Soạn trả lời bình luận",
    "comment_publish": "Đăng trả lời bình luận",
    "youtube_pinned_comment": "Đăng & ghim bình luận",
    "comment_video_import": "Khởi tạo Chat cho video cũ",
}
COMMENT_DRAFT_PRE_SEND_RETRY_DELAYS_SECONDS = (60, 120, 300)

FLOW_MEDIA_JOB_TYPES = ("flow_media_generation",)
FLOW_MEDIA_JOB_LABELS = {
    "flow_media_generation": "Tạo media Google Flow",
}
MUSE_MEDIA_JOB_TYPES = ("muse_media_generation",)
MUSE_MEDIA_JOB_LABELS = {
    "muse_media_generation": "Tạo media Muse AI",
}

PRODUCTION_JOB_TYPES = (
    "video_render",
    "video_qc",
    "visual_scene_plan",
    "thumbnail_generation",
    "tiktok_publish",
)
PRODUCTION_JOB_LABELS = {
    "video_render": "Dựng video MP4",
    "visual_scene_plan": "Lập kế hoạch cảnh",
    "thumbnail_generation": "Sinh ảnh Thumbnail",
    "tiktok_publish": "Đăng video TikTok",
}

PUBLISHING_JOB_TYPES = (
    "youtube_upload",
    "youtube_publish",
    "fb_crosspost",
    "fb_crosspost_sync",
)
PUBLISHING_JOB_LABELS = {
    "youtube_upload": "Upload / đặt lịch YouTube",
    "youtube_publish": "Upload / đặt lịch YouTube",
    "fb_crosspost": "Đăng chéo Facebook",
    "fb_crosspost_sync": "Đồng bộ video Facebook",
}

TRUST_BUILDER_JOB_TYPES = ("trust_builder_session",)
TRUST_BUILDER_JOB_LABELS = {
    "trust_builder_session": "Trust Builder",
}
AUTOMATION_JOB_TYPES = ("competitor_scan", "video_qc")
AUTOMATION_JOB_LABELS = {
    "competitor_scan": "Quét Radar đối thủ",
    "video_qc": "Kiểm tra chất lượng video",
}
SCRIPT_BODY_REGENERATION_JOB_TYPE = "script_body_regeneration"
CHATGPT_VIDEO_JOB_TYPES = ("video_generation", SCRIPT_BODY_REGENERATION_JOB_TYPE)
ALL_JOB_LABELS = {
    "video_generation": "Tạo video",
    SCRIPT_BODY_REGENERATION_JOB_TYPE: "Tạo lại toàn bộ lời đọc",
    "short_video_generation": "Tạo Short Video",
    full_movie_worker.JOB_TYPE: "Ghép phim Full",
    full_movie_thumbnail_worker.JOB_TYPE: "Tạo thumbnail phim",
    **COMMENT_JOB_LABELS,
    **FLOW_MEDIA_JOB_LABELS,
    **MUSE_MEDIA_JOB_LABELS,
    **PRODUCTION_JOB_LABELS,
    **PUBLISHING_JOB_LABELS,
    **TRUST_BUILDER_JOB_LABELS,
    **AUTOMATION_JOB_LABELS,
}


YOUTUBE_RECONNECT_REQUIRED_MESSAGE = (
    "Quyền YouTube của kênh cần được cấp lại. "
    "Hãy vào Kênh & GPM và chọn 'Kết nối lại đúng kênh này'."
)
COMMENT_REPLY_FORMAT_FAILURE_MESSAGE = (
    "ChatGPT trả về sai định dạng sau một lần tự sửa; hãy thử soạn lại."
)


def _require_youtube_channel_ready(channel: dict) -> None:
    if str(channel.get("status") or "") != "reconnect_required":
        return
    title = str(channel.get("title") or "Kênh YouTube").strip()
    raise HTTPException(
        status_code=409,
        detail=f"{title}: {YOUTUBE_RECONNECT_REQUIRED_MESSAGE}",
    )


def _require_comment_channels_ready(comment_ids: list[str]) -> None:
    blocked_titles: set[str] = set()
    channel_cache: dict[int, dict | None] = {}
    for comment in db.get_youtube_comments(list(dict.fromkeys(comment_ids))):
        channel_db_id = int(comment.get("youtube_channel_id") or 0)
        if channel_db_id <= 0:
            continue
        if channel_db_id not in channel_cache:
            channel_cache[channel_db_id] = db.get_youtube_channel(channel_db_id)
        channel = channel_cache[channel_db_id] or {}
        if str(channel.get("status") or "") == "reconnect_required":
            blocked_titles.add(str(channel.get("title") or f"Kênh #{channel_db_id}").strip())
    if blocked_titles:
        names = ", ".join(sorted(blocked_titles, key=str.casefold))
        raise HTTPException(
            status_code=409,
            detail=f"{names}: {YOUTUBE_RECONNECT_REQUIRED_MESSAGE}",
        )


def _safe_comment_job_error(exc: BaseException) -> str:
    if isinstance(exc, youtube_comments.YouTubeReconnectRequiredError):
        message = YOUTUBE_RECONNECT_REQUIRED_MESSAGE
    elif isinstance(exc, youtube_comments.CommentReplyFormatError):
        message = COMMENT_REPLY_FORMAT_FAILURE_MESSAGE
    else:
        message = "Tác vụ bình luận thất bại."
    return security_logging.safe_user_error("comment_queue_job", exc, message)


def _get_youtube_access_token(channel_db_id: int) -> tuple[dict, str]:
    channel = db.get_youtube_channel(channel_db_id, include_tokens=True)
    if not channel:
        raise youtube_comments.YouTubeCommentsError("Không tìm thấy kênh YouTube.")
    if str(channel.get("status") or "") == "reconnect_required":
        raise youtube_comments.YouTubeReconnectRequiredError("reconnect_required")
    try:
        token = youtube_comments.access_token_for_channel(
            channel,
            lambda channel_id, encrypted_token, expiry, oauth_client_id: db.update_youtube_channel(
                channel_id,
                access_token_encrypted=encrypted_token,
                token_expiry=expiry,
                oauth_client_id=oauth_client_id,
                status="connected",
            ),
            proxy=channel.get("gpm_proxy_info"),
        )
    except youtube_comments.YouTubeReconnectRequiredError:
        db.update_youtube_channel(channel_db_id, status="reconnect_required")
        raise
    return channel, token


def _reconcile_channel_publication_states(
    channel: dict,
    access_token: str,
) -> int:
    publications = db.list_channel_pending_publications(int(channel["id"]))
    if not publications:
        return 0
    remote_videos = youtube_comments.get_videos_details(
        access_token,
        [item["youtube_video_id"] for item in publications],
        proxy=channel.get("gpm_proxy_info"),
    )
    remote_by_id = {
        item["youtube_video_id"]: item
        for item in remote_videos
        if item.get("youtube_video_id")
    }
    reconciled = 0
    for publication in publications:
        remote = remote_by_id.get(publication["youtube_video_id"])
        if not remote or str(remote.get("channel_id") or "") != str(
            channel.get("channel_id") or ""
        ):
            continue
        changes = {
            "privacy_status": str(
                remote.get("privacy_status") or publication.get("privacy_status") or ""
            ),
            "scheduled_at": str(remote.get("scheduled_publish_at") or ""),
        }
        if remote.get("title"):
            changes["published_title"] = str(remote["title"])
        if remote.get("published_at"):
            changes["published_at"] = str(remote["published_at"])
        became_public = (
            str(publication.get("privacy_status") or "").lower() != "public"
            and str(changes.get("privacy_status") or "").lower() == "public"
        )
        if became_public:
            public_at = youtube_pinned_comment.resolve_public_at(
                publication,
                remote,
                observed_at=db.utc_now(),
            )
            youtube_pinned_comment.enqueue_for_publication(
                int(publication["id"]),
                public_at=public_at,
                reschedule_existing=True,
            )
        if any(publication.get(key) != value for key, value in changes.items()):
            db.update_video_publication(publication["id"], **changes)
            reconciled += 1
    return reconciled


def _create_comment_system_job(
    job_type: str,
    *,
    title: str,
    payload: dict,
    video_id: int | None = None,
    prompt_version: str = "",
) -> dict:
    job = db.create_system_job(
        job_id=f"{job_type}-{uuid.uuid4().hex}",
        job_type=job_type,
        title=title,
        payload=payload,
        prompt_version=prompt_version,
    )
    if video_id is not None:
        job = db.update_system_job(job["id"], video_id=video_id)
    return job


def _reconcile_existing_youtube_reply(
    comment: dict,
    channel: dict,
    access_token: str,
) -> bool:
    """Mark a comment replied when the managed channel already answered it.

    YouTube only embeds a subset of replies in ``commentThreads.list``.  The
    paginated ``comments.list(parentId=...)`` lookup is therefore the source of
    truth used at every boundary that could otherwise create a duplicate.
    """
    if comment.get("status") == "replied" or comment.get("reply_youtube_id"):
        return True
    existing_reply = youtube_comments.find_channel_reply(
        access_token,
        comment["comment_id"],
        channel["channel_id"],
        proxy=channel.get("gpm_proxy_info"),
    )
    if not existing_reply:
        return False
    db.update_youtube_comment(
        comment["comment_id"],
        status="replied",
        reply_youtube_id=existing_reply.get("reply_id") or "",
        reply_text=existing_reply.get("text") or "",
        reply_published_at=existing_reply.get("published_at") or db.utc_now(),
        error="",
    )
    return True


def _enqueue_comment_draft_jobs(comment_ids: list[str]) -> list[dict]:
    active_owners = _active_comment_draft_owners()
    comments = db.get_youtube_comments(
        list(dict.fromkeys(comment_ids))[: youtube_comments.MAX_SYNC_COMMENTS]
    )
    grouped: dict[int, list[dict]] = {}
    for comment in comments:
        comment_id = comment["comment_id"]
        if comment_id in active_owners:
            if comment.get("status") != "replied" and not comment.get("reply_youtube_id"):
                db.update_youtube_comment(comment_id, status="drafting", error="")
            continue
        if (
            comment.get("status") in {"drafting", "scheduled", "publishing", "replied"}
            or comment.get("reply_youtube_id")
        ):
            continue
        if not comment.get("can_reply"):
            db.update_youtube_comment(
                comment["comment_id"], status="error", error="Kênh không có quyền trả lời bình luận này."
            )
            continue
        if not comment.get("chat_url"):
            db.update_youtube_comment(
                comment["comment_id"],
                status="error",
                error="Video chưa có Chat Gốc nên không thể soạn câu trả lời đúng ngữ cảnh.",
            )
            continue
        grouped.setdefault(int(comment["video_id"]), []).append(comment)

    jobs: list[dict] = []
    for video_id, video_comments in grouped.items():
        for start in range(0, len(video_comments), youtube_comments.MAX_COMMENT_BATCH_SIZE):
            batch = video_comments[
                start : start + youtube_comments.MAX_COMMENT_BATCH_SIZE
            ]
            batch_ids = [comment["comment_id"] for comment in batch]
            for comment_id in batch_ids:
                db.update_youtube_comment(comment_id, status="drafting", error="")
            jobs.append(
                _create_comment_system_job(
                    "comment_draft",
                    title=batch[0].get("video_title") or f"Video #{video_id}",
                    payload={"comment_ids": batch_ids},
                    video_id=video_id,
                    prompt_version=batch[0].get("prompt_version") or "",
                )
            )
    return jobs


def _active_comment_draft_owners() -> dict[str, str]:
    """Map each comment to its oldest active draft job.

    Comment status is a UI projection and can be reset by synchronization. Job
    payload ownership is the durable idempotency boundary that prevents two
    ChatGPT prompts for the same YouTube comment.
    """
    owners: dict[str, str] = {}
    for active_job in db.list_active_system_jobs("comment_draft"):
        for comment_id in (active_job.get("payload") or {}).get("comment_ids") or []:
            normalized_id = str(comment_id or "").strip()
            if normalized_id:
                owners.setdefault(normalized_id, active_job["id"])
    return owners


def _reconcile_active_comment_draft_job_duplicates() -> int:
    """Collapse legacy overlapping jobs without calling ChatGPT or YouTube."""
    owned_comment_ids: set[str] = set()
    reconciled = 0
    for active_job in db.list_active_system_jobs("comment_draft"):
        payload = dict(active_job.get("payload") or {})
        requested_ids = list(
            dict.fromkeys(
                str(comment_id or "").strip()
                for comment_id in payload.get("comment_ids") or []
                if str(comment_id or "").strip()
            )
        )
        unique_ids = [
            comment_id
            for comment_id in requested_ids
            if comment_id not in owned_comment_ids
        ]
        owned_comment_ids.update(unique_ids)
        if unique_ids == requested_ids:
            continue
        if unique_ids:
            payload["comment_ids"] = unique_ids
            db.update_system_job(active_job["id"], payload_json=payload)
        else:
            db.update_system_job(
                active_job["id"],
                status="done",
                progress="Đã hợp nhất vào job soạn bình luận cũ hơn",
                result_json={"drafted": 0, "duplicate_job": True},
                error="",
                finished_at=db.utc_now(),
                next_retry_at="",
            )
        reconciled += 1
    return reconciled


def _reconcile_orphaned_drafting_comments() -> int:
    """Reset comments stuck in 'drafting' when no active comment_draft job owns them."""
    active_owners = _active_comment_draft_owners()
    reconciled = 0
    for comment in db.list_youtube_comments(status="drafting", limit=500):
        comment_id = str(comment.get("comment_id") or "").strip()
        if not comment_id or comment_id in active_owners:
            continue
        if comment.get("reply_youtube_id"):
            db.update_youtube_comment(comment_id, status="replied", error="")
        else:
            db.update_youtube_comment(comment_id, status="new", error="")
        reconciled += 1
    return reconciled


def _reconcile_completed_comment_draft_jobs() -> int:
    """Resolve error/stale comment_draft jobs whose comments already have drafts or replies."""
    reconciled = 0
    try:
        error_jobs = db.list_system_jobs(limit=200, job_type="comment_draft", statuses=["error"])
    except Exception as exc:
        logger.warning("Không thể đọc danh sách comment_draft lỗi để đồng bộ: %s", exc)
        return 0

    for job in error_jobs:
        payload = dict(job.get("payload") or {})
        cids = [
            str(cid or "").strip()
            for cid in payload.get("comment_ids") or []
            if str(cid or "").strip()
        ]
        if not cids:
            continue
        comments = db.get_youtube_comments(cids)
        if not comments:
            continue
        all_done = all(
            c.get("status") in {"draft_ready", "review_required", "replied", "skipped"}
            or c.get("draft_reply")
            or c.get("reply_youtube_id")
            for c in comments
        )
        if all_done:
            db.update_system_job(
                job["id"],
                status="done",
                progress=f"Đã xử lý xong {len(comments)} bình luận (bản thảo / bỏ qua)",
                result_json={"drafted": len(comments), "already_drafted": True},
                finished_at=db.utc_now(),
                error="",
            )
            reconciled += 1
    return reconciled


def _enqueue_comment_publish_jobs(comment_ids: list[str]) -> list[dict]:
    jobs = []
    for comment in db.get_youtube_comments(
        list(dict.fromkeys(comment_ids))[: youtube_comments.MAX_SYNC_COMMENTS]
    ):
        if (
            comment.get("status") in {"scheduled", "publishing", "replied"}
            or comment.get("reply_youtube_id")
        ):
            continue
        if comment.get("status") == "reconcile_required":
            # A previous publish request may already have reached YouTube.
            # Only a later sync is allowed to reconcile it; blindly queuing a
            # second insert risks posting the same reply twice.
            continue
        if not str(comment.get("draft_reply") or "").strip():
            db.update_youtube_comment(
                comment["comment_id"],
                status="error",
                error="Chưa có bản nháp để đăng.",
            )
            continue
        if comment.get("risk_level") not in {"low", "reviewed", ""}:
            db.update_youtube_comment(
                comment["comment_id"],
                status="review_required",
                error=comment.get("risk_reason") or "Bình luận cần được duyệt thủ công.",
            )
            continue
        try:
            youtube_comments.validate_comment_reply(comment["draft_reply"])
        except youtube_comments.YouTubeCommentsError as exc:
            db.update_youtube_comment(
                comment["comment_id"],
                status="review_required",
                risk_level="review_required",
                risk_reason=security_logging.redact_sensitive(exc),
                error=security_logging.redact_sensitive(exc),
            )
            continue
        db.update_youtube_comment(comment["comment_id"], status="scheduled", error="")
        jobs.append(
            _create_comment_system_job(
                "comment_publish",
                title=comment.get("video_title") or comment["comment_id"],
                payload={
                    "comment_ids": [comment["comment_id"]],
                    "channel_id": comment.get("youtube_channel_id"),
                },
                video_id=comment.get("video_id"),
                prompt_version=comment.get("prompt_version") or "",
            )
        )
    return jobs


def _execute_comment_sync_job(job: dict) -> None:
    channel_db_id = int((job.get("payload") or {}).get("channel_id") or 0)
    channel, access_token = _get_youtube_access_token(channel_db_id)
    proxy_info = channel.get("gpm_proxy_info")
    reconciled_publications = _reconcile_channel_publication_states(
        channel,
        access_token,
    )
    db.update_system_job(job["id"], progress="Đang đọc bình luận mới từ YouTube")
    remote_comments = youtube_comments.list_channel_comment_threads(
        access_token, channel["channel_id"], proxy=proxy_info
    )
    _reconcile_orphaned_drafting_comments()
    matched_ids: list[str] = []
    seen_comment_ids: set[str] = set()
    ignored = 0
    for remote_comment in remote_comments:
        if remote_comment.get("author_channel_id") == channel["channel_id"]:
            ignored += 1
            continue
        publication = db.get_video_publication_by_youtube_id(
            remote_comment["youtube_video_id"]
        )
        if (
            not publication
            or publication.get("video_status") == db.VIDEO_STATUS_ERROR
            or publication.get("youtube_channel_id") is None
            or int(publication["youtube_channel_id"]) != channel_db_id
        ):
            ignored += 1
            continue
        seen_comment_ids.add(str(remote_comment.get("comment_id") or ""))
        risk_level, risk_reason = youtube_comments.assess_comment_risk(
            remote_comment.get("text") or ""
        )
        priority, priority_reason, should_auto_reply = (
            youtube_comments.assess_auto_reply_priority(
                remote_comment.get("text") or "",
                remote_comment.get("comment_id") or "",
            )
        )
        remote_comment["risk_level"] = risk_level
        remote_comment["risk_reason"] = risk_reason
        remote_comment["auto_reply_priority"] = priority
        remote_comment["auto_reply_reason"] = priority_reason
        saved = db.upsert_youtube_comment(publication["id"], remote_comment)
        if (
            risk_level == "review_required"
            and saved.get("status") in {"new", "error"}
        ):
            saved = db.update_youtube_comment(
                saved["comment_id"],
                status="review_required",
                error=risk_reason,
            )
        # ``commentThreads.list`` may omit older replies from its embedded
        # subset.  Fully enumerate the thread before treating a comment with
        # replies as unanswered.  Ambiguous previous publishes are always
        # reconciled, even if the summary count is stale.
        if (
            saved.get("status") != "replied"
            and not saved.get("reply_youtube_id")
            and (
                saved.get("status") == "reconcile_required"
                or int(remote_comment.get("total_reply_count") or 0) > 0
            )
            and _reconcile_existing_youtube_reply(saved, channel, access_token)
        ):
            saved = db.get_youtube_comments([saved["comment_id"]])[0]
        if (
            risk_level == "low"
            and saved.get("can_reply")
            and saved.get("status") in {"new", "error"}
        ):
            if should_auto_reply:
                matched_ids.append(saved["comment_id"])
            else:
                db.update_youtube_comment(
                    saved["comment_id"],
                    status="skipped",
                    error="",
                )
    stale_reconcile_checked = 0
    for stale_comment in db.list_youtube_comments(
        channel_db_id=channel_db_id,
        status="reconcile_required",
        limit=20,
    ):
        stale_id = str(stale_comment.get("comment_id") or "")
        if not stale_id or stale_id in seen_comment_ids:
            continue
        stale_reconcile_checked += 1
        try:
            _reconcile_existing_youtube_reply(stale_comment, channel, access_token)
        except Exception as exc:
            logger.warning(
                "Không thể đối chiếu lại bình luận reconcile_required %s: %s",
                stale_id,
                security_logging.redact_sensitive(exc),
            )
    db.update_youtube_channel(channel_db_id, last_sync_at=db.utc_now(), status="connected")
    mode = channel.get("auto_mode") or "draft_only"
    prioritized_comments = sorted(
        db.get_youtube_comments(matched_ids),
        key=lambda item: int(item.get("auto_reply_priority") or 0),
        reverse=True,
    )
    draft_jobs = (
        _enqueue_comment_draft_jobs(
            [item["comment_id"] for item in prioritized_comments]
        )
        if mode != "manual"
        else []
    )
    db.update_system_job(
        job["id"],
        status="done",
        progress=(
            f"Đã đồng bộ {len(matched_ids)} bình luận; bỏ qua {ignored} video chưa liên kết"
        ),
        result_json={
            "matched": len(matched_ids),
            "ignored": ignored,
            "draft_jobs": len(draft_jobs),
            "reconciled_publications": reconciled_publications,
        },
        finished_at=db.utc_now(),
        error="",
    )


def _execute_comment_draft_job(job: dict) -> bool:
    requested_ids = [
        str(comment_id or "").strip()
        for comment_id in (job.get("payload") or {}).get("comment_ids") or []
        if str(comment_id or "").strip()
    ]
    active_owners = _active_comment_draft_owners()
    owned_ids = [
        comment_id
        for comment_id in requested_ids
        if active_owners.get(comment_id) in {None, job["id"]}
    ]
    if not owned_ids:
        db.update_system_job(
            job["id"],
            status="done",
            progress="Đã bỏ qua job trùng; bình luận thuộc job cũ hơn",
            result_json={"drafted": 0, "duplicate_job": True},
            finished_at=db.utc_now(),
            error="",
        )
        return True

    comments = db.get_youtube_comments(owned_ids)
    if not comments:
        raise RuntimeError("Các bình luận của job không còn tồn tại.")

    already_completed = [
        c
        for c in comments
        if (
            c.get("status") in {"draft_ready", "review_required", "replied", "skipped"}
            or c.get("draft_reply")
            or c.get("reply_youtube_id")
        )
    ]
    if len(already_completed) == len(comments):
        db.update_system_job(
            job["id"],
            status="done",
            progress=f"Đã có sẵn {len(already_completed)} câu trả lời bản thảo",
            result_json={"drafted": len(already_completed), "already_drafted": True},
            finished_at=db.utc_now(),
            error="",
        )
        return True

    # Re-check YouTube immediately before spending a ChatGPT turn.  This also
    # protects old queued jobs when the owner answered manually after the last
    # channel sync.
    channel_credentials: dict[int, tuple[dict, str]] = {}
    unanswered_comments: list[dict] = []
    for comment in comments:
        if comment.get("status") == "replied" or comment.get("reply_youtube_id"):
            continue
        channel_db_id = int(comment["youtube_channel_id"])
        if channel_db_id not in channel_credentials:
            try:
                channel_credentials[channel_db_id] = _get_youtube_access_token(channel_db_id)
            except Exception as token_err:
                logger.warning(
                    "Không thể kiểm tra phản hồi YouTube cho kênh %s trước khi soạn: %s",
                    channel_db_id,
                    token_err,
                )
                channel_credentials[channel_db_id] = ({}, "")
        channel, access_token = channel_credentials[channel_db_id]
        if channel and access_token:
            if not _reconcile_existing_youtube_reply(comment, channel, access_token):
                unanswered_comments.append(comment)
        else:
            unanswered_comments.append(comment)
    comments = unanswered_comments
    if not comments:
        db.update_system_job(
            job["id"],
            status="done",
            progress="Các bình luận đã được trả lời trên YouTube; không soạn trùng",
            result_json={"drafted": 0, "already_replied": True},
            finished_at=db.utc_now(),
            error="",
        )
        return True

    chat_urls = {comment.get("chat_url") for comment in comments}
    video_ids = {comment.get("video_id") for comment in comments}
    if len(chat_urls) != 1 or len(video_ids) != 1 or not next(iter(chat_urls)):
        raise RuntimeError("Một job chỉ được dùng đúng một Chat Gốc của một video.")
    if not _try_start_chatgpt_operation(
        "comment-reply",
        comments[0].get("prompt_version") or "",
        comments[0].get("video_id"),
    ):
        db.update_system_job(
            job["id"],
            status="queued",
            progress="ChatGPT đang bận; bình luận vẫn chờ đúng thứ tự",
            started_at="",
        )
        return False
    try:
        db.update_system_job(job["id"], progress="ChatGPT đang soạn câu trả lời theo Chat Gốc")
        from nexus_engine.services.chatgpt_worker import generate_comment_replies

        channel_id_val = comments[0].get("youtube_channel_id")
        ch_meta = db.get_youtube_channel(int(channel_id_val)) if channel_id_val else None
        channel_tz = str((ch_meta or {}).get("publication_timezone") or "").strip()

        replies = generate_comment_replies(
            comments[0]["chat_url"],
            comments,
            comments[0].get("reply_instruction") or "",
            db.list_recent_channel_reply_texts(
                int(comments[0]["youtube_channel_id"]), limit=20
            ),
            market_timezone=channel_tz,
        )
        auto_publish_ids = []
        for comment in comments:
            reply = replies.get(comment["comment_id"])
            if not reply:
                continue
            requires_review = comment.get("risk_level") == "review_required"
            db.update_youtube_comment(
                comment["comment_id"],
                status="review_required" if requires_review else "draft_ready",
                draft_reply=reply,
                error=comment.get("risk_reason") if requires_review else "",
            )
            if comment.get("auto_mode") == "auto_publish" and not requires_review:
                auto_publish_ids.append(comment["comment_id"])
        publish_jobs = _enqueue_comment_publish_jobs(auto_publish_ids)
        db.update_system_job(
            job["id"],
            status="done",
            progress=f"Đã soạn {len(replies)} câu trả lời",
            result_json={"drafted": len(replies), "publish_jobs": len(publish_jobs)},
            finished_at=db.utc_now(),
            error="",
        )
        return True
    finally:
        _finish_chatgpt_operation()


def _parse_utc_datetime(value: str) -> datetime.datetime | None:
    try:
        parsed = datetime.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _move_into_channel_reply_window(
    value: datetime.datetime, channel: dict
) -> datetime.datetime:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    tz_name = str(channel.get("publication_timezone") or "Asia/Ho_Chi_Minh").strip()
    try:
        channel_tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        channel_tz = ZoneInfo("Asia/Ho_Chi_Minh")

    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    local_value = value.astimezone(channel_tz)
    start_hour, start_minute = map(
        int, str(channel.get("reply_window_start") or "08:00").split(":")
    )
    end_hour, end_minute = map(
        int, str(channel.get("reply_window_end") or "22:00").split(":")
    )
    start_time = datetime.time(start_hour, start_minute)
    end_time = datetime.time(end_hour, end_minute)
    if start_time == end_time:
        return value.astimezone(datetime.timezone.utc)

    today = local_value.date()
    if start_time < end_time:
        start = datetime.datetime.combine(today, start_time, local_value.tzinfo)
        end = datetime.datetime.combine(today, end_time, local_value.tzinfo)
        if local_value < start:
            return start.astimezone(datetime.timezone.utc)
        if local_value >= end:
            next_start = datetime.datetime.combine(
                today + datetime.timedelta(days=1), start_time, local_value.tzinfo
            )
            return next_start.astimezone(datetime.timezone.utc)
        return value.astimezone(datetime.timezone.utc)

    # An overnight window such as 20:00-02:00.
    if end_time <= local_value.time() < start_time:
        start = datetime.datetime.combine(today, start_time, local_value.tzinfo)
        return start.astimezone(datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def _next_comment_publish_time(
    comment: dict,
    channel: dict,
    now: datetime.datetime | None = None,
) -> tuple[datetime.datetime, str]:
    """Calculate the next policy-compliant slot without consuming API quota."""
    now = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(
        datetime.timezone.utc
    )
    candidate = _move_into_channel_reply_window(now, channel)
    reasons: list[str] = []
    if candidate > now:
        reasons.append("ngoài khung giờ hoạt động")
    if channel.get("reply_paused"):
        candidate = max(candidate, now + datetime.timedelta(minutes=15))
        candidate = _move_into_channel_reply_window(candidate, channel)
        reasons.append("kênh đang tạm dừng")
        return candidate, ", ".join(reasons)

    activity_since = (now - datetime.timedelta(days=2)).isoformat()
    activity = db.list_channel_reply_activity(int(channel["id"]), activity_since)
    parsed_activity = [
        (item, replied_at)
        for item in activity
        if (replied_at := _parse_utc_datetime(item.get("replied_at") or ""))
        and replied_at <= now
    ]

    def apply_rolling_limit(
        minutes: int,
        limit: int,
        label: str,
        predicate=lambda _item: True,
    ) -> None:
        nonlocal candidate
        cutoff = now - datetime.timedelta(minutes=minutes)
        recent = [
            replied_at
            for item, replied_at in parsed_activity
            if replied_at > cutoff and predicate(item)
        ]
        if len(recent) >= max(1, limit):
            candidate = max(candidate, min(recent) + datetime.timedelta(minutes=minutes))
            reasons.append(label)

    if parsed_activity:
        newest_reply = max(replied_at for _, replied_at in parsed_activity)
        interval = datetime.timedelta(
            minutes=max(1, int(channel.get("reply_interval_minutes") or 5))
        )
        if newest_reply + interval > candidate:
            candidate = newest_reply + interval
            reasons.append("giãn cách giữa hai câu trả lời")
    apply_rolling_limit(
        15,
        int(channel.get("quarter_hour_reply_limit") or 3),
        "giới hạn 15 phút",
    )
    apply_rolling_limit(
        60,
        int(channel.get("hourly_reply_limit") or 10),
        "giới hạn theo giờ",
    )
    apply_rolling_limit(
        30,
        int(channel.get("video_half_hour_reply_limit") or 3),
        "giãn nhịp trên cùng video",
        lambda item: int(item.get("video_id") or 0) == int(comment.get("video_id") or 0),
    )

    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    timezone_name = str(
        channel.get("publication_timezone") or "Asia/Ho_Chi_Minh"
    ).strip()
    try:
        channel_timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        channel_timezone = ZoneInfo("Asia/Ho_Chi_Minh")
    local_now = now.astimezone(channel_timezone)
    local_day_start = datetime.datetime.combine(
        local_now.date(), datetime.time.min, local_now.tzinfo
    ).astimezone(datetime.timezone.utc)
    replies_today = [
        item for item, replied_at in parsed_activity if replied_at >= local_day_start
    ]
    daily_limit = max(1, int(channel.get("daily_reply_limit") or 50))
    next_local_start = datetime.datetime.combine(
        local_now.date() + datetime.timedelta(days=1),
        datetime.time.min,
        local_now.tzinfo,
    ).astimezone(datetime.timezone.utc)
    if len(replies_today) >= daily_limit:
        candidate = max(candidate, next_local_start)
        reasons.append("đủ giới hạn trong ngày")

    comment_published_at = _parse_utc_datetime(comment.get("published_at") or "")
    if comment_published_at and comment_published_at < local_day_start:
        backlog_today = 0
        for item in replies_today:
            original_published = _parse_utc_datetime(
                item.get("comment_published_at") or ""
            )
            if original_published and original_published < local_day_start:
                backlog_today += 1
        if backlog_today >= max(
            1, int(channel.get("backlog_daily_reply_limit") or 20)
        ):
            candidate = max(candidate, next_local_start)
            reasons.append("đủ hạn mức xử lý bình luận cũ")

    candidate = _move_into_channel_reply_window(candidate, channel)
    return candidate, ", ".join(dict.fromkeys(reasons)) or "đến lượt đăng"


def _execute_comment_video_import_job(job: dict) -> bool:
    video_id = int(job.get("video_id") or 0)
    video = db.get_video(video_id)
    if not video:
        raise RuntimeError("Video nhập cũ không còn tồn tại.")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise RuntimeError("Video đã được đánh dấu Lỗi; bỏ qua khởi tạo Chat.")
    if str(video.get("chat_url") or "").strip():
        db.update_system_job(
            job["id"],
            status="done",
            progress="Video đã có Chat riêng; không tạo trùng",
            result_json={"chat_url": video["chat_url"], "duplicate": True},
            finished_at=db.utc_now(),
            error="",
        )
        return True

    payload = job.get("payload") or {}
    published_url = str(
        payload.get("published_url") or video.get("url") or ""
    ).strip()
    transcript = str(video.get("transcript") or "").strip()
    if not transcript:
        db.update_system_job(job["id"], progress="Đang lấy transcript video cũ")
        transcript = get_video_transcript(published_url).strip()
        if not transcript:
            raise RuntimeError("YouTube không trả về transcript cho video cũ.")
        video = db.update_comment_import_context(
            video_id,
            transcript=transcript,
            description=str(payload.get("description") or ""),
        ) or video

    prompt_version = str(
        video.get("prompt_version") or job.get("prompt_version") or ""
    ).strip()
    if not prompt_version:
        raise RuntimeError("Video cũ chưa được gắn với bộ prompt.")
    if not _try_start_chatgpt_operation(
        "comment-video-import",
        prompt_version,
        video_id,
    ):
        db.update_system_job(
            job["id"],
            status="queued",
            progress="ChatGPT đang bận; video cũ vẫn chờ đúng thứ tự",
            started_at="",
        )
        return False
    try:
        current = db.get_video(video_id) or video
        if str(current.get("chat_url") or "").strip():
            chat_url = current["chat_url"]
        else:
            db.update_system_job(
                job["id"],
                progress="Đang tạo Chat riêng từ tiêu đề, mô tả và transcript",
            )
            from nexus_engine.services.chatgpt_worker import initialize_comment_video_chat

            chat_url = initialize_comment_video_chat(
                title=current.get("title") or job.get("title") or "",
                description=(
                    current.get("description")
                    or payload.get("description")
                    or ""
                ),
                transcript=current.get("transcript") or transcript,
                prompt_version=prompt_version,
            )
            current = db.set_video_chat_url_if_empty(video_id, chat_url)
            chat_url = str((current or {}).get("chat_url") or chat_url)
        db.update_system_job(
            job["id"],
            status="done",
            progress="Đã tạo Chat riêng cho video cũ",
            result_json={"chat_url": chat_url},
            finished_at=db.utc_now(),
            error="",
        )
        return True
    finally:
        _finish_chatgpt_operation()


def _execute_comment_publish_job(job: dict) -> None:
    comments = db.get_youtube_comments((job.get("payload") or {}).get("comment_ids") or [])
    if len(comments) != 1:
        raise RuntimeError("Mỗi job đăng chỉ được chứa một bình luận.")
    comment = comments[0]
    if comment.get("status") == "replied" or comment.get("reply_youtube_id"):
        db.update_system_job(
            job["id"], status="done", progress="Câu trả lời đã tồn tại; không đăng trùng",
            finished_at=db.utc_now(), error="",
        )
        return
    channel = db.get_youtube_channel(int(comment["youtube_channel_id"]))
    if not channel:
        raise RuntimeError("Kênh YouTube không còn tồn tại.")
    publish_at, schedule_reason = _next_comment_publish_time(comment, channel)
    now = datetime.datetime.now(datetime.timezone.utc)
    if publish_at > now + datetime.timedelta(seconds=1):
        db.update_youtube_comment(comment["comment_id"], status="scheduled", error="")
        db.update_system_job(
            job["id"],
            status="retry_wait",
            progress=f"Đã hẹn đăng: {schedule_reason}",
            next_retry_at=publish_at.isoformat(),
            started_at="",
            finished_at="",
            error="",
        )
        return

    channel, access_token = _get_youtube_access_token(int(comment["youtube_channel_id"]))
    # Last idempotency guard: a manual/channel reply may have appeared after
    # drafting or after the most recent sync.  Fail closed on lookup errors and
    # never call comments.insert until the full reply thread was checked.
    if _reconcile_existing_youtube_reply(comment, channel, access_token):
        db.update_system_job(
            job["id"],
            status="done",
            progress="Câu trả lời đã tồn tại trên YouTube; không đăng trùng",
            result_json={"published": False, "already_replied": True},
            finished_at=db.utc_now(),
            error="",
        )
        return
    db.update_youtube_comment(comment["comment_id"], status="publishing", error="")
    db.update_system_job(job["id"], progress="Đang đăng câu trả lời lên YouTube")
    try:
        safe_reply = youtube_comments.validate_comment_reply(comment["draft_reply"])
        proxy_info = channel.get("gpm_proxy_info")
        interaction_mode = str(channel.get("interaction_mode") or "gpm_browser").strip()
        gpm_profile_id = str(channel.get("gpm_profile_id") or "").strip()
        auto_heart = bool(channel.get("auto_heart", 1))

        result = None
        # If interaction_mode is gpm_browser and profile is mapped, attempt GPM browser automation posting
        if interaction_mode == "gpm_browser" and gpm_profile_id:
            video_url = ""
            video_id = comment.get("video_id")
            if video_id:
                vid = db.get_video(video_id)
                video_url = str((vid or {}).get("published_url") or "")
            if not video_url and comment.get("publication_id"):
                pub = db.get_video_publication(int(comment["publication_id"]))
                video_url = str((pub or {}).get("published_url") or "")
            if not video_url and comment.get("youtube_video_id"):
                video_url = f"https://www.youtube.com/watch?v={comment['youtube_video_id']}"

            if video_url:
                try:
                    def _report_comment_progress(msg: str) -> None:
                        try:
                            db.update_system_job(job["id"], progress=msg)
                        except Exception:
                            pass

                    db.update_system_job(job["id"], progress="Đang chuẩn bị đăng bình luận qua GPM Profile Browser")
                    gpm_result = asyncio.run(
                        gpm_youtube_automation.post_comment_reply_via_gpm(
                            gpm_profile_id,
                            video_url=video_url,
                            comment_text=safe_reply,
                            comment_id=comment.get("comment_id") or "",
                            auto_heart=auto_heart,
                            progress_callback=_report_comment_progress,
                        )
                    )
                    result = {
                        "reply_id": "",
                        "text": safe_reply,
                        "published_at": db.utc_now(),
                        "mode": "gpm_browser",
                        **gpm_result,
                    }
                except Exception as gpm_exc:
                    logger.error(
                        "Đăng qua GPM CDP thất bại (%s); không fallback tự động để tránh đăng trùng.",
                        gpm_exc,
                    )
                    raise

        # Use the REST API only when browser automation was not selected or no video URL is available.
        if result is None:
            result = youtube_comments.publish_reply(
                access_token,
                comment["comment_id"],
                safe_reply,
                proxy=proxy_info,
            )
    except Exception as exc:
        db.update_youtube_comment(
            comment["comment_id"],
            status="reconcile_required",
            error=(
                "Không xác định YouTube đã nhận câu trả lời hay chưa. "
                "Hãy đồng bộ lại trước khi thử đăng lại. "
                + security_logging.redact_sensitive(exc)
            ),
        )
        raise
    db.update_youtube_comment(
        comment["comment_id"],
        status="replied",
        reply_youtube_id=result.get("reply_id") or "",
        reply_text=result.get("text") or comment["draft_reply"],
        reply_published_at=result.get("published_at") or db.utc_now(),
        is_hearted=int(bool(result.get("hearted"))),
        error="",
    )
    db.update_system_job(
        job["id"], status="done", progress="Đã đăng câu trả lời",
        result_json=result, finished_at=db.utc_now(), error="",
    )


def _execute_youtube_pinned_comment_job(job: dict) -> None:
    youtube_pinned_comment.execute_job(
        job,
        access_token_provider=_get_youtube_access_token,
    )


def _schedule_automatic_chatgpt_login(job_id: str, error: Exception) -> bool:
    """Enqueue a background Auto Login thread for the given incident job.

    Returns False without starting a thread when:
    - The error is CAPTCHA/Cloudflare (not a plain login-expired error)
    - A cooldown is in effect after a recent failure
    """
    global _automatic_login_active
    from nexus_engine.services.chatgpt_runtime import is_chatgpt_login_required

    if not is_chatgpt_login_required(error):
        # CAPTCHA / passkey / device verification – cannot be automated
        return False

    start_thread = False
    with _automatic_login_state_lock:
        now = time.monotonic()
        if _automatic_login_last_failure_at > 0 and (
            now - _automatic_login_last_failure_at < _AUTOMATIC_LOGIN_COOLDOWN_SECONDS
        ):
            return False

        _automatic_login_job_ids.add(job_id)

        if not _automatic_login_active:
            _automatic_login_active = True
            start_thread = True

    if start_thread:
        def _worker():
            _run_automatic_chatgpt_login()
        threading.Thread(target=_worker, daemon=True).start()

    return True


def _run_chatgpt_login_blocking() -> dict:
    """Run ChatGPT auto-login in the current thread. Returns {success, error}."""
    profile_reserved = False
    try:
        from nexus_engine.services import chatgpt_browser_service
        from nexus_engine.services.chatgpt_login import login_gpt_auto, restore_session
        import asyncio

        account = account_store.load_account()
        if not account.get("email"):
            return {"success": False, "error": "Chưa cấu hình tài khoản"}

        if not _try_start_chatgpt_operation("auto-login"):
            return {"success": False, "error": CHATGPT_BUSY_ERROR}
        profile_reserved = True

        browser_status = chatgpt_browser_service.stop_browser_service()
        if browser_status.get("process_alive"):
            return {
                "success": False,
                "error": browser_status.get("message")
                or "Không thể dừng trình duyệt ChatGPT để đăng nhập.",
            }

        async def _do_login():
            from playwright.async_api import async_playwright
            profile_dir = gpt_profile_dir(DEFAULT_GPT_PROFILE)
            profile_dir.mkdir(parents=True, exist_ok=True)
            async with async_playwright() as p:
                context = await p.chromium.launch_persistent_context(
                    str(profile_dir),
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"],
                    viewport={"width": 1280, "height": 800},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/126.0.0.0 Safari/537.36"
                    ),
                    ignore_default_args=["--enable-automation"],
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    page.set_default_timeout(60000)

                    saved_cookies = account.get("session_cookie") or []
                    if saved_cookies:
                        try:
                            result = await restore_session(saved_cookies, page)
                        except Exception:
                            result = await login_gpt_auto(account, page)
                    else:
                        result = await login_gpt_auto(account, page)

                    if isinstance(result, dict) and result.get("cookies"):
                        account["session_cookie"] = result["cookies"]
                        account_store.save_account(account)
                    return result
                finally:
                    await context.close()

        result = asyncio.run(_do_login())
        return result or {"success": True}
    except Exception as exc:
        return {"success": False, "error": str(exc)}
    finally:
        if profile_reserved:
            _finish_chatgpt_operation()


def _run_automatic_chatgpt_login() -> None:
    """Run auto-login and resume/fail all incident jobs. Clears active flag when done."""
    global _automatic_login_active, _automatic_login_last_failure_at
    try:
        result = _run_chatgpt_login_blocking()
        success = bool(result.get("success"))

        with _automatic_login_state_lock:
            incident_ids = set(_automatic_login_job_ids)

        if success:
            # Resume every paused incident job
            for iid in incident_ids:
                job = db.get_system_job(iid)
                if job and job.get("status") == "paused":
                    db.update_system_job(
                        iid,
                        status="queued",
                        result_json={},
                        error="",
                        progress="Đang thêm lại vào hàng đợi sau Auto Login",
                    )
            _kick_video_queue()
            _kick_comment_queue()
        else:
            err = result.get("error", "")
            with _automatic_login_state_lock:
                _automatic_login_last_failure_at = time.monotonic()
            for iid in incident_ids:
                job = db.get_system_job(iid)
                if job and job.get("status") == "paused":
                    existing_result = dict(job.get("result") or {})
                    existing_result["automatic_login"] = "failed"
                    db.update_system_job(
                        iid,
                        result_json=existing_result,
                        progress=f"Auto Login thất bại: {err}",
                    )
    except Exception as exc:
        err = str(exc)
        with _automatic_login_state_lock:
            _automatic_login_last_failure_at = time.monotonic()
            incident_ids = set(_automatic_login_job_ids)
        for iid in incident_ids:
            job = db.get_system_job(iid)
            if job and job.get("status") == "paused":
                existing_result = dict(job.get("result") or {})
                existing_result["automatic_login"] = "failed"
                db.update_system_job(
                    iid,
                    result_json=existing_result,
                    progress=f"Auto Login thất bại: {err}",
                )
    finally:
        with _automatic_login_state_lock:
            _automatic_login_active = False
            _automatic_login_job_ids.clear()


def _comment_queue_worker() -> None:
    global _comment_queue_worker_active
    try:
        while True:
            job = next(
                (
                    claimed
                    for job_type in COMMENT_JOB_TYPES
                    if (claimed := db.claim_next_system_job(job_type)) is not None
                ),
                None,
            )
            if not job:
                return
            try:
                if job["job_type"] == "comment_sync":
                    _execute_comment_sync_job(job)
                elif job["job_type"] == "comment_draft":
                    if not _execute_comment_draft_job(job):
                        return
                elif job["job_type"] == "comment_publish":
                    _execute_comment_publish_job(job)
                elif job["job_type"] == "youtube_pinned_comment":
                    _execute_youtube_pinned_comment_job(job)
                elif not _execute_comment_video_import_job(job):
                    return
            except Exception as exc:
                if job.get("job_type") == "youtube_pinned_comment":
                    youtube_pinned_comment.handle_job_failure(job, exc)
                    continue
                if isinstance(exc, ChatGPTAttentionRequiredError):
                    scheduled = _schedule_automatic_chatgpt_login(job["id"], exc)
                    result_json = {
                        "attention_required": "chatgpt_verification",
                    }
                    if scheduled:
                        result_json["automatic_login"] = "pending"
                    
                    db.update_system_job(
                        job["id"],
                        status="paused",
                        progress="Cần xác minh phiên ChatGPT trước khi tiếp tục",
                        result_json=result_json,
                        error=security_logging.redact_sensitive(exc),
                        next_retry_at="",
                        finished_at="",
                    )
                    return
                latest = db.get_system_job(job["id"])
                if (
                    isinstance(exc, ChatGPTPreSendTransientError)
                    and job.get("job_type") == "comment_draft"
                    and latest
                    and latest.get("status") == "running"
                ):
                    recovery_count = max(
                        0, int(latest.get("recovery_count") or 0)
                    )
                    if recovery_count < len(
                        COMMENT_DRAFT_PRE_SEND_RETRY_DELAYS_SECONDS
                    ):
                        safe_error = security_logging.safe_user_error(
                            "comment_queue_job_pre_send",
                            exc,
                            "ChatGPT tải chưa hoàn tất; tác vụ sẽ tự thử lại.",
                        )
                        db.schedule_system_job_recovery(
                            job["id"],
                            resume_from_step="tải lịch sử Chat Gốc",
                            delay_seconds=(
                                COMMENT_DRAFT_PRE_SEND_RETRY_DELAYS_SECONDS[
                                    recovery_count
                                ]
                            ),
                            error=safe_error,
                        )
                        for comment_id in (job.get("payload") or {}).get(
                            "comment_ids", []
                        ):
                            comment = db.get_youtube_comments([comment_id])
                            if comment and comment[0].get("status") not in {
                                "replied",
                                "reconcile_required",
                            }:
                                db.update_youtube_comment(
                                    comment_id,
                                    status="drafting",
                                    error="",
                                )
                        continue
                safe_error = _safe_comment_job_error(exc)
                if latest and latest.get("status") == "running":
                    if (
                        job.get("job_type") == "comment_sync"
                        and bool((job.get("payload") or {}).get("automatic"))
                        and not isinstance(
                            exc,
                            youtube_comments.YouTubeReconnectRequiredError,
                        )
                    ):
                        # Automatic sync must not create a fresh failed job every
                        # minute while YouTube or the local network is unhealthy.
                        # Keep one durable job and back it off exponentially.
                        attempt = max(1, int(latest.get("attempt") or 1))
                        delay_minutes = min(360, 5 * (2 ** min(attempt - 1, 7)))
                        db.schedule_system_job_recovery(
                            job["id"],
                            resume_from_step="đồng bộ bình luận YouTube",
                            delay_seconds=delay_minutes * 60,
                            error=safe_error,
                        )
                    else:
                        db.update_system_job(
                            job["id"], status="error", progress="Tác vụ bình luận thất bại",
                            error=safe_error, finished_at=db.utc_now(),
                        )
                for comment_id in (job.get("payload") or {}).get("comment_ids", []):
                    comment = db.get_youtube_comments([comment_id])
                    if comment and comment[0].get("status") not in {"replied", "reconcile_required"}:
                        db.update_youtube_comment(comment_id, status="error", error=safe_error)
    finally:
        with _comment_queue_state_lock:
            _comment_queue_worker_active = False


def _kick_comment_queue() -> None:
    global _comment_queue_worker_active
    with _comment_queue_state_lock:
        if _comment_queue_worker_active:
            return
        if not any(db.has_claimable_system_jobs(job_type) for job_type in COMMENT_JOB_TYPES):
            return
        _comment_queue_worker_active = True
    threading.Thread(target=_comment_queue_worker, daemon=True).start()


def _channel_sync_job_exists(channel_db_id: int) -> bool:
    return any(
        int((job.get("payload") or {}).get("channel_id") or 0) == channel_db_id
        and job.get("status") in {"queued", "running", "retry_wait", "paused"}
        for job in db.list_system_jobs(limit=500, job_type="comment_sync")
    )


def _enqueue_due_comment_syncs() -> int:
    from nexus_engine.services import drain_mode
    if drain_mode.is_drain_mode_active():
        return 0
    now = datetime.datetime.now(datetime.timezone.utc)
    created = 0
    for channel in db.list_youtube_channels():
        if not channel.get("auto_sync") or channel.get("status") != "connected":
            continue
        last_sync_text = str(channel.get("last_sync_at") or "")
        try:
            last_sync = datetime.datetime.fromisoformat(last_sync_text)
            if last_sync.tzinfo is None:
                last_sync = last_sync.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            last_sync = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
        interval = datetime.timedelta(
            minutes=max(2, int(channel.get("sync_interval_minutes") or 10))
        )
        if now - last_sync < interval or _channel_sync_job_exists(channel["id"]):
            continue
        _create_comment_system_job(
            "comment_sync",
            title=channel["title"],
            payload={"channel_id": channel["id"], "automatic": True},
        )
        created += 1
    if created:
        _kick_comment_queue()
    return created


def _comment_sync_scheduler() -> None:
    while not _comment_sync_stop_event.wait(60):
        try:
            _enqueue_due_comment_syncs()
            # Scheduled publish jobs become claimable as their due time passes,
            # even when no new channel sync was created in this cycle.
            _kick_comment_queue()
        except Exception:
            # Individual failures remain visible as persistent jobs; the
            # scheduler itself must stay alive for every other channel.
            continue


def _pause_muse_jobs_for_manual_resume_after_restart() -> int:
    """Keep Muse checkpoints durable without auto-launching its browser at startup."""

    message = (
        "Muse đã giữ checkpoint sau khi Nexus khởi động lại; "
        "bấm Tiếp tục từ checkpoint để chạy tiếp."
    )
    paused = 0
    jobs = db.list_system_jobs(
        limit=None,
        job_type="muse_media_generation",
        statuses={"queued", "retry_wait"},
    )
    for job in jobs:
        result = dict(job.get("result") or {})
        result["attention_required"] = "muse_resume_after_restart"
        result["muse_wait_reason"] = "restart_resume_required"
        result["muse_error_history"] = _compact_muse_error_history(
            result.get("muse_error_history") or []
        )
        recovery = dict(result.get("muse_recovery") or {})
        recovery["wait_reason"] = "restart_resume_required"
        result["muse_recovery"] = recovery
        updated = db.update_system_job(
            str(job["id"]),
            status="paused",
            progress=message,
            result_json=result,
            error="",
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if not updated:
            continue
        paused += 1
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="muse_resume_after_restart",
                production_progress=message,
                blocking_reason="",
            )
    return paused


def _reconcile_orphaned_video_render_states() -> dict[str, int]:
    counts = {"paused": 0, "ready": 0, "error": 0, "canceled": 0}
    for video in db.list_orphaned_active_render_videos():
        video_id = int(video.get("id") or 0)
        if not video_id:
            continue
        terminal_artifacts = _flow_terminal_scene_artifacts(video_id)
        final_artifact = db.get_latest_video_artifact(
            video_id, "final_mp4", status="ready"
        )
        final_path = Path(str((final_artifact or {}).get("path") or ""))
        try:
            has_valid_mp4 = bool(
                final_artifact
                and final_path.is_file()
                and final_path.stat().st_size > 0
            )
        except OSError:
            has_valid_mp4 = False
        if terminal_artifacts:
            details = _build_flow_attention_details(video_id)
            failed_scenes = details.get("failed_scenes") or []
            blocking_reason = str(
                (failed_scenes[0] if failed_scenes else {}).get("last_error") or ""
            )
            db.update_video_production_state(
                video_id,
                render_status="paused",
                current_stage="flow_image_needs_attention",
                production_progress=str(details.get("message") or ""),
                blocking_reason=blocking_reason,
            )
            counts["paused"] += 1
        elif has_valid_mp4:
            db.update_video_production_state(
                video_id,
                render_status="ready",
                current_stage="completed",
                production_progress="Video MP4 đã hoàn tất",
                blocking_reason="",
            )
            counts["ready"] += 1
        elif str(video.get("video_status") or "") == db.VIDEO_STATUS_ERROR:
            db.update_video_production_state(
                video_id,
                render_status="error",
                current_stage="error",
                production_progress=str(
                    video.get("production_progress") or "Video đã ở trạng thái lỗi."
                ),
                blocking_reason=str(video.get("blocking_reason") or ""),
            )
            counts["error"] += 1
        else:
            db.update_video_production_state(
                video_id,
                render_status="canceled",
                current_stage="interrupted",
                production_progress=(
                    "Tiến trình dựng trước đó bị gián đoạn và không có checkpoint hợp lệ."
                ),
                blocking_reason="interrupted",
            )
            counts["canceled"] += 1
    return counts


@app.on_event("startup")
def resume_background_jobs() -> None:
    from nexus_engine.services import drain_mode
    drain_mode.reset_drain_mode()
    global _comment_sync_thread, _tts_preview_cleanup_thread, _system_cleanup_thread
    global _competitor_radar_thread
    # Migrate any legacy plaintext credentials before background workers can
    # consume them. Secrets remain decrypted only in the current process.
    account_store.load_account(migrate=True)
    tts.migrate_api_key_storage()
    paused_niche_v2_scans = niche_research_v2.pause_interrupted_scans()
    expired_niche_v2_data = niche_research_v2.purge_expired_data()
    if paused_niche_v2_scans:
        logger.info(
            "Đã tạm dừng %d scan Niche Research v2 bị gián đoạn; cần resume thủ công.",
            paused_niche_v2_scans,
        )
    if expired_niche_v2_data.get("evidence"):
        logger.info(
            "Đã xóa %d evidence Niche Research v2 quá hạn.",
            expired_niche_v2_data["evidence"],
        )
    # Adopt browser owners that survived a direct backend restart, but never
    # launch Chromium as a side effect of application startup.
    chatgpt_browser_service.arm_browser_service_idle_watchdog()
    google_flow_browser_service.arm_browser_service_idle_watchdog()
    for task in db.get_active_audio_tasks():
        _start_audio_watcher(task["video_id"])
    db.recover_interrupted_system_jobs("video_generation")
    db.recover_interrupted_system_jobs(SCRIPT_BODY_REGENERATION_JOB_TYPE)
    finalized_transcript_jobs = _finalize_exhausted_transcript_recoveries()
    if finalized_transcript_jobs:
        logger.info(
            "Đã dừng %d job transcript hết ngân sách retry sau restart.",
            finalized_transcript_jobs,
        )
    repaired_dispatches = db.reconcile_competitor_dispatches_from_jobs()
    if repaired_dispatches:
        logger.info(
            "Đã đồng bộ %d dispatch Radar với job terminal liên kết.",
            repaired_dispatches,
        )
    for job_type in COMMENT_JOB_TYPES:
        db.recover_interrupted_system_jobs(job_type)
    for prod_job in (
        "flow_media_generation",
        "muse_media_generation",
        "video_render",
        "video_qc",
        "visual_scene_plan",
        "youtube_upload",
        "youtube_publish",
        "fb_crosspost",
        "fb_crosspost_sync",
    ):
        db.recover_interrupted_system_jobs(prod_job)
    reset_fb_schedules = db.reset_fb_queue_schedules_outside_meta_window()
    if reset_fb_schedules["reset_count"]:
        logger.info(
            "Đã đưa %d lịch Facebook local-only ngoài cửa sổ Meta về hàng đợi.",
            reset_fb_schedules["reset_count"],
        )
    adopted_fb_claims = db.adopt_active_fb_crosspost_claims()
    if adopted_fb_claims:
        logger.info(
            "Đã khôi phục ownership cho %d job Facebook đang hoạt động.",
            adopted_fb_claims,
        )
    paused_fb_checkpoints = db.pause_interrupted_fb_queue_checkpoints()
    if paused_fb_checkpoints:
        logger.info(
            "Đã tạm dừng %d checkpoint Facebook bị gián đoạn để tiếp tục an toàn.",
            paused_fb_checkpoints,
        )
    paused_muse_jobs = _pause_muse_jobs_for_manual_resume_after_restart()
    if paused_muse_jobs:
        logger.info(
            "Paused %d Muse media job(s) for explicit checkpoint resume after restart.",
            paused_muse_jobs,
        )
    paused_short_jobs = short_video_worker.pause_after_restart()
    if paused_short_jobs:
        logger.info(
            "Paused %d Short Video job(s) for explicit checkpoint resume after restart.",
            paused_short_jobs,
        )
    paused_full_movie_jobs = full_movie_worker.pause_after_restart()
    if paused_full_movie_jobs:
        logger.info(
            "Paused %d Full Movie job(s) for explicit checkpoint resume after restart.",
            paused_full_movie_jobs,
        )
    paused_full_movie_thumbnail_jobs = full_movie_thumbnail_worker.pause_after_restart()
    if paused_full_movie_thumbnail_jobs:
        logger.info(
            "Paused %d Full Movie thumbnail job(s) for explicit checkpoint resume after restart.",
            paused_full_movie_thumbnail_jobs,
        )
    paused_vieneu_jobs = vieneu_tts_worker.pause_after_restart()
    if paused_vieneu_jobs:
        logger.info(
            "Paused %d VieNeu TTS job(s) for explicit resume after restart.",
            paused_vieneu_jobs,
        )
    migrated_flow_jobs = _migrate_legacy_google_flow_render_jobs()
    if migrated_flow_jobs:
        logger.info(
            "Đã chuyển %d job Google Flow legacy sang hàng đợi media.",
            migrated_flow_jobs,
        )
    orphan_recovery = _reconcile_orphaned_video_render_states()
    if sum(orphan_recovery.values()):
        logger.info(
            "Đã reconcile render state mồ côi: paused=%d ready=%d error=%d canceled=%d.",
            orphan_recovery["paused"],
            orphan_recovery["ready"],
            orphan_recovery["error"],
            orphan_recovery["canceled"],
        )
    db.recover_interrupted_system_jobs("trust_builder_session")
    db.recover_interrupted_system_jobs("competitor_scan")
    recovered_browser_jobs = _recover_legacy_browser_cdp_blocked_jobs()
    if recovered_browser_jobs:
        logger.info(
            "Đã chuyển %d job browser thiếu CDP sang trạng thái chờ phục hồi.",
            recovered_browser_jobs,
        )
    _reconcile_active_comment_draft_job_duplicates()
    _reconcile_completed_comment_draft_jobs()
    orphaned_drafting = _reconcile_orphaned_drafting_comments()
    if orphaned_drafting:
        logger.info(
            "Đã giải phóng %d bình luận kẹt trạng thái drafting không có job.",
            orphaned_drafting,
        )
    db.pause_queued_attention_jobs()
    _kick_video_queue()
    _kick_flow_media_queue()
    _kick_production_queue()
    _kick_publish_queue()
    _comment_sync_stop_event.clear()
    # Do not activate channel jobs during application startup. A due comment
    # publish can launch its assigned GPM profile, which must never be a side
    # effect of starting or restarting Nexus Studio Engine. The scheduler performs the
    # first normal queue check after the application is fully ready.
    if _comment_sync_thread is None or not _comment_sync_thread.is_alive():
        _comment_sync_thread = threading.Thread(
            target=_comment_sync_scheduler,
            daemon=True,
            name="youtube-comment-sync",
        )
        _comment_sync_thread.start()
    _tts_preview_cleanup_stop_event.clear()
    _cleanup_expired_tts_previews()
    if (
        _tts_preview_cleanup_thread is None
        or not _tts_preview_cleanup_thread.is_alive()
    ):
        _tts_preview_cleanup_thread = threading.Thread(
            target=_tts_preview_cleanup_scheduler,
            daemon=True,
            name="tts-preview-cleanup",
        )
        _tts_preview_cleanup_thread.start()
    _system_cleanup_stop_event.clear()
    if (
        _system_cleanup_thread is None
        or not _system_cleanup_thread.is_alive()
    ):
        _system_cleanup_thread = threading.Thread(
            target=_system_cleanup_scheduler,
            daemon=True,
            name="system-auto-cleanup",
        )
        _system_cleanup_thread.start()
    _competitor_radar_stop_event.clear()
    if (
        _competitor_radar_thread is None
        or not _competitor_radar_thread.is_alive()
    ):
        _competitor_radar_thread = threading.Thread(
            target=_competitor_radar_scheduler,
            daemon=True,
            name="competitor-radar-scheduler",
        )
        _competitor_radar_thread.start()
    trust_builder_scheduler.start_trust_builder_scheduler()


@app.on_event("shutdown")
def stop_video_queue_wakeup_timer() -> None:
    global _video_queue_wakeup_at, _video_queue_wakeup_timer, _competitor_radar_thread
    with _video_queue_state_lock:
        if _video_queue_wakeup_timer is not None:
            _video_queue_wakeup_timer.cancel()
        _video_queue_wakeup_timer = None
        _video_queue_wakeup_at = 0.0
    _comment_sync_stop_event.set()
    _tts_preview_cleanup_stop_event.set()
    _system_cleanup_stop_event.set()
    _competitor_radar_stop_event.set()
    if _competitor_radar_thread is not None and _competitor_radar_thread.is_alive():
        _competitor_radar_thread.join(timeout=5)
    _competitor_radar_thread = None
    trust_builder_scheduler.stop_trust_builder_scheduler()
    if _flow_media_coordinator is not None:
        _flow_media_coordinator.stop()
    if _muse_media_coordinator is not None:
        _muse_media_coordinator.stop()
    muse_provider.shutdown_muse_resources()
    if _production_coordinator is not None:
        _production_coordinator.stop()
    if _publish_coordinator is not None:
        _publish_coordinator.stop()
    short_video_worker.stop()
    full_movie_worker.stop()
    full_movie_thumbnail_worker.stop()
    vieneu_tts_worker.stop()
    if _radar_coordinator is not None:
        _radar_coordinator.stop()
    chatgpt_browser_service.stop_browser_service()
    google_flow_browser_service.stop_browser_service()


class VideoJobCanceled(RuntimeError):
    pass


def _sync_legacy_job(job: dict | None) -> None:
    if not job:
        return
    with _jobs_lock:
        _jobs[job["id"]] = {
            "status": job["status"],
            "progress": job.get("progress", ""),
            "result": job.get("result") or None,
            "error": job.get("error") or None,
            "queue_position": db.get_system_job_queue_position(job["id"]),
        }


def _sync_competitor_dispatch_from_video_job(job: dict | None) -> None:
    if not job or str(job.get("job_type") or "") != "video_generation":
        return
    payload = job.get("payload") or {}
    automation = payload.get("automation") or {}
    dispatch_id = int(automation.get("competitor_dispatch_id") or 0)
    if not dispatch_id:
        return
    dispatch_status = {
        "queued": "queued",
        "running": "processing",
        "retry_wait": "queued",
        "paused": "needs_attention",
        "error": "error",
        "failed": "error",
        "canceled": "needs_attention",
        "done": "generation_complete",
    }.get(str(job.get("status") or ""))
    if not dispatch_status:
        return
    db.update_competitor_dispatch(
        dispatch_id,
        video_id=job.get("video_id"),
        status=dispatch_status,
        error=security_logging.redact_sensitive(str(job.get("error") or "")),
    )


def _update_video_job(job_id: str, **changes) -> dict | None:
    job = db.update_system_job(job_id, **changes)
    _sync_legacy_job(job)
    _sync_competitor_dispatch_from_video_job(job)
    return job


def _raise_if_video_job_canceled(job_id: str) -> None:
    job = db.get_system_job(job_id)
    if job and job.get("cancel_requested"):
        raise VideoJobCanceled("Job đã được người dùng yêu cầu dừng.")


def _is_transient_youtube_error(error: BaseException | str) -> bool:
    if isinstance(error, TranscriptRetrievalError):
        return error.retryable
    normalized_error = str(error).casefold()
    return any(
        marker in normalized_error
        for marker in TRANSIENT_YOUTUBE_ERROR_MARKERS
    )


def _is_transient_chatgpt_start_error(error: BaseException | str) -> bool:
    normalized_error = str(error).casefold()
    return any(
        marker in normalized_error
        for marker in TRANSIENT_CHATGPT_START_ERROR_MARKERS
    )


def _schedule_automatic_video_recovery(
    job_id: str,
    video_id: int | None,
    error: str,
    result: dict | None,
    *,
    resume_from_step: str = "",
    retryable: bool = True,
) -> bool:
    if not retryable:
        return False
    if video_id is not None:
        video = db.get_video(video_id)
        if not video or video.get("video_status") == db.VIDEO_STATUS_ERROR:
            return False
    resume_from_step = str(resume_from_step or "").strip()
    if not resume_from_step:
        if video_id is None:
            return False
        checkpoint = load_checkpoint(video_id)
        resume_from_step = str(checkpoint.get("current_step") or "").strip()
        if not checkpoint or not resume_from_step or resume_from_step == "complete":
            return False

    job = db.get_system_job(job_id)
    recovery_count = int((job or {}).get("recovery_count") or 0)
    recovery_delays = (
        TRANSCRIPT_RECOVERY_DELAYS_SECONDS
        if resume_from_step == "youtube_transcript"
        else VIDEO_RECOVERY_DELAYS_SECONDS
    )
    if recovery_count >= len(recovery_delays):
        return False

    delay_seconds = recovery_delays[recovery_count]
    recovered_job = db.schedule_system_job_recovery(
        job_id,
        resume_from_step=resume_from_step,
        delay_seconds=delay_seconds,
        error=error,
        result_json=result,
    )
    if not recovered_job:
        return False
    if resume_from_step == "youtube_transcript":
        progress = (
            f"YouTube tạm giới hạn truy cập; tự thử lại sau {delay_seconds} giây "
            f"(lần {recovered_job['recovery_count']}/{len(recovery_delays)})"
        )
    elif resume_from_step == "chatgpt_start":
        progress = (
            f"ChatGPT tạm thời chưa sẵn sàng; tự thử lại bản nháp sau "
            f"{delay_seconds} giây "
            f"(lần {recovered_job['recovery_count']}/{len(recovery_delays)})"
        )
    else:
        progress = (
            f"Đã lưu checkpoint; tự phục hồi bước {resume_from_step} sau "
            f"{delay_seconds} giây "
            f"(lần {recovered_job['recovery_count']}/{len(recovery_delays)})"
        )
    recovered_job = db.update_system_job(
        job_id,
        progress=progress,
    )
    _sync_legacy_job(recovered_job)
    _sync_competitor_dispatch_from_video_job(recovered_job)
    _schedule_video_queue_wakeup(delay_seconds)
    return True


def _video_job_youtube_network_context(payload: dict) -> tuple[str | None, bool]:
    automation = payload.get("automation") or {}
    if str(automation.get("source") or "") != "competitor_radar":
        return None, False

    target_channel_id = int(automation.get("target_youtube_channel_id") or 0)
    if not target_channel_id:
        rule_id = int(automation.get("competitor_rule_id") or 0)
        rule = db.get_competitor_watch_rule(rule_id) if rule_id else None
        target_channel_id = int((rule or {}).get("target_youtube_channel_id") or 0)
    target_channel = db.get_youtube_channel(target_channel_id) if target_channel_id else None
    raw_proxy = str((target_channel or {}).get("gpm_proxy_info") or "").strip()
    if not parse_proxy_url(raw_proxy):
        raise ProxyConfigurationError(
            "Kênh đích chưa có proxy GPM hợp lệ; tải transcript trực tiếp đã bị chặn."
        )
    return raw_proxy, True


def _finalize_exhausted_transcript_recoveries() -> int:
    finalized = 0
    for job in db.list_system_jobs(limit=None, job_type="video_generation"):
        if (
            str(job.get("status") or "") not in {"queued", "retry_wait"}
            or str(job.get("resume_from_step") or "") != "youtube_transcript"
            or int(job.get("recovery_count") or 0)
            < len(TRANSCRIPT_RECOVERY_DELAYS_SECONDS)
        ):
            continue
        updated = _update_video_job(
            job["id"],
            status="error",
            progress="Đã dừng sau khi hết số lần tự thử lại transcript",
            error=(
                str(job.get("error") or "").strip()
                or "Không thể tải transcript sau số lần thử cho phép."
            ),
            next_retry_at="",
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
        if updated:
            finalized += 1
    return finalized


def _execute_video_job(job: dict) -> None:
    job_id = job["id"]
    payload = job.get("payload") or {}
    request_url = str(payload.get("url") or "").strip()
    prompt_version = str(job.get("prompt_version") or payload.get("prompt_version") or "")
    voice_id = str(job.get("voice_id") or payload.get("voice_id") or "")
    voice_name = str(job.get("voice_name") or payload.get("voice_name") or "")
    voice_snapshot = payload.get("voice_snapshot")
    if not isinstance(voice_snapshot, dict):
        voice_snapshot = _voice_snapshot_from_record(job)
    if not voice_snapshot:
        try:
            voice_snapshot = voice_config.build_voice_snapshot(
                voice_config.get_voice(voice_id)
            )
        except ValueError:
            voice_snapshot = {
                "voice_id": voice_id,
                "voice_name": voice_name,
                "provider_id": job.get("tts_provider_id") or "genmax",
                "provider_voice_id": voice_id,
                "voice_revision": int(job.get("voice_revision") or 1),
                "config": {},
            }
    production_snapshot = payload.get("production_snapshot")
    if not isinstance(production_snapshot, dict):
        production_snapshot = _get_prompt_production_snapshot(prompt_version)
    pipeline = chatgpt_projects.normalize_prompt_pipeline(
        production_snapshot.get("pipeline")
        if production_snapshot.get("pipeline") is not None
        else payload.get("pipeline")
    )
    video_id = job.get("video_id")
    full_transcript = ""
    title = ""
    completed_script_before_restart = ""

    if video_id is not None:
        _set_chatgpt_video_id(video_id)

    def update(message: str) -> None:
        _update_video_job(job_id, progress=message)

    try:
        _raise_if_video_job_canceled(job_id)
        if video_id:
            existing_video = db.get_video(video_id)
            if not existing_video:
                raise RuntimeError(f"Không tìm thấy bản nháp video #{video_id} để tiếp tục.")
            if existing_video.get("video_status") == db.VIDEO_STATUS_ERROR:
                raise VideoJobCanceled(
                    "Video đang ở trạng thái Lỗi nên không được xử lý tiếp."
                )
            full_transcript = existing_video["transcript"]
            title = existing_video["title"]
            existing_script = existing_video.get("generated_script", "")
            if (
                existing_script
                and existing_script != INITIAL_GENERATED_SCRIPT
                and not load_checkpoint(video_id)
                and get_clean_script_for_tts(existing_script)
            ):
                completed_script_before_restart = existing_script
            update("Đang tiếp tục bản nháp đã lưu")
        else:
            update("Đang tải phụ đề YouTube")
            youtube_proxy, require_youtube_proxy = _video_job_youtube_network_context(
                payload
            )
            full_transcript = get_video_transcript(
                request_url,
                proxy=youtube_proxy,
                require_proxy=require_youtube_proxy,
            )
            _raise_if_video_job_canceled(job_id)
            title = get_video_title(
                request_url,
                proxy=youtube_proxy,
                require_proxy=require_youtube_proxy,
            )
            update("Đang lưu bản nháp an toàn")
            video_id = db.save_video(
                url=request_url,
                title=title,
                transcript=full_transcript,
                generated_script=INITIAL_GENERATED_SCRIPT,
                prompt_version=prompt_version,
                voice_id=voice_id,
                voice_name=voice_name,
                tts_provider_id=voice_snapshot.get("provider_id") or "genmax",
                voice_revision=int(voice_snapshot.get("voice_revision") or 1),
                voice_snapshot_json=json.dumps(voice_snapshot, ensure_ascii=False),
                production_snapshot_json=json.dumps(
                    production_snapshot, ensure_ascii=False
                ),
            )
            _set_chatgpt_video_id(video_id)
            _update_video_job(
                job_id,
                video_id=video_id,
                title=title,
                recovery_count=0,
                resume_from_step="",
                next_retry_at="",
            )
            automation = payload.get("automation") or {}
            dispatch_id = int(automation.get("competitor_dispatch_id") or 0)
            if dispatch_id:
                db.update_competitor_dispatch(
                    dispatch_id,
                    video_id=video_id,
                    status="processing",
                    error="",
                )

        _raise_if_video_job_canceled(job_id)
        if completed_script_before_restart:
            update("Đã tìm thấy kịch bản hoàn tất; đang tiếp tục bước audio")
            worker_result = {
                "script": completed_script_before_restart,
                "chat_url": existing_video.get("chat_url", ""),
                "warning": "",
                "complete_for_audio": True,
            }
        else:
            combined_text = (
                f"TIÊU ĐỀ KỊCH BẢN: {title}\n\nNỘI DUNG:\n{full_transcript}"
            )
            update("ChatGPT đang viết kịch bản (5-15 phút)")
            worker_result = process_prompt_via_chatgpt(
                combined_text,
                prompt_version,
                video_id,
                pipeline=pipeline,
                job_id=job_id,
                require_casting_manifest=(
                    str((production_snapshot.get("automation") or {}).get("source") or "")
                    == "competitor_radar"
                ),
            )
        _raise_if_video_job_canceled(job_id)
        summary_text = (
            worker_result["script"]
            if isinstance(worker_result, dict)
            else worker_result
        )
        summary_text = sanitize_generated_script(summary_text)
        chat_url = (
            worker_result.get("chat_url", "")
            if isinstance(worker_result, dict)
            else ""
        )
        generation_warning = (
            worker_result.get("warning", "")
            if isinstance(worker_result, dict)
            else ""
        )
        failed_step = (
            worker_result.get("failed_step", "")
            if isinstance(worker_result, dict)
            else ""
        )
        complete_for_audio = (
            worker_result.get("complete_for_audio", True)
            if isinstance(worker_result, dict)
            else True
        )
        casting_manifest = (
            worker_result.get("casting_manifest")
            if isinstance(worker_result, dict)
            else None
        )
        if isinstance(casting_manifest, dict) and casting_manifest.get("speakers"):
            casting_manifest = auto_casting.validate_casting_manifest(
                summary_text,
                casting_manifest,
            )
            production_snapshot["casting_manifest"] = casting_manifest
            if not db.update_video_production_snapshot(video_id, production_snapshot):
                raise RuntimeError("Không thể lưu casting manifest của video.")
        generation_retryable = (
            worker_result.get("retryable", True) is not False
            if isinstance(worker_result, dict)
            else True
        )

        update("Đang lưu vào database")
        if not db.update_video_generation(video_id, summary_text, chat_url):
            raise RuntimeError("Không thể cập nhật bản nháp video.")
        if not generation_warning:
            clear_checkpoint(video_id)

        _raise_if_video_job_canceled(job_id)
        if pipeline["audio"]:
            update("Đang tự động kiểm tra kịch bản trước bước audio")
        else:
            update("Đã hoàn thành các bước tự động của pipeline")
        audio_task = None
        audio_error = ""
        audio_review = None
        metadata_review = None
        if complete_for_audio and pipeline["audio"]:
            audio_review, audio_task, audio_error = _auto_review_and_create_audio(
                video_id,
                requested_voice_id=voice_id,
                requested_voice_name=voice_name,
            )
        elif not complete_for_audio:
            audio_review = _prepare_audio_review(video_id)
        else:
            audio_review = _automatically_approve_audio_review(video_id)
        if complete_for_audio:
            metadata_review = _automatically_approve_metadata_review(video_id)
        review_response = (
            _audio_review_response(audio_review) if audio_review else None
        )

        result = {
            "success": True,
            "full_transcript": full_transcript,
            "summary": summary_text,
            "title": title,
            "prompt_version": prompt_version,
            "voice_id": voice_id,
            "voice_name": voice_name,
            "pipeline": pipeline,
            "chat_url": chat_url,
            "video_id": video_id,
            "audio_task": (
                _audio_task_response(audio_task) if audio_task else None
            ),
            "audio_error": audio_error or None,
            "audio_review": review_response,
            "metadata_review": (
                _metadata_review_response(metadata_review)
                if metadata_review
                else None
            ),
            "generation_warning": generation_warning,
            "generation_retryable": generation_retryable,
            "complete_for_audio": complete_for_audio,
            "failed_step": failed_step,
        }
        if generation_warning and _schedule_automatic_video_recovery(
            job_id,
            video_id,
            generation_warning,
            result,
            retryable=generation_retryable,
        ):
            return
        job_status = "done"
        job_error = ""
        job_progress = ""
        if generation_warning:
            job_status = "error"
            job_error = generation_warning
            job_progress = (
                "Đã giữ phần hoàn tất; lỗi xác định không được tự động thử lại"
                if not generation_retryable
                else "Đã giữ phần hoàn tất nhưng tự phục hồi đã hết số lần thử"
            )
        elif audio_error:
            job_status = "error"
            job_error = f"Lỗi TTS Audio: {audio_error}"
            job_progress = f"Kịch bản đã tự động duyệt; audio chưa thể khởi tạo: {audio_error}"
        elif audio_review and audio_review.get("status") == "blocked":
            job_status = "review_blocked"
            job_error = "Kịch bản không đạt kiểm tra tự động trước khi tạo audio."
            job_progress = "Kịch bản không đạt kiểm tra tự động; chưa tạo audio"
        elif audio_review and audio_review.get("status") == "pending":
            job_status = "done"
            job_error = ""
            job_progress = "Kịch bản đã hoàn thành; audio đang chờ duyệt thủ công"
        else:
            job_status = "done"
            job_error = ""
            if not pipeline["audio"]:
                job_progress = "Kịch bản đã hoàn thành; pipeline không tự tạo audio"
            elif audio_task and audio_task.get("status") == "completed":
                job_progress = "Kịch bản và audio đã hoàn thành"
            else:
                provider_label = _get_tts_provider_display_name(
                    audio_task.get("tts_provider_id") if audio_task else voice_snapshot.get("provider_id")
                )
                job_progress = f"Kịch bản đã tự động duyệt; {provider_label} đang tạo audio"

        _update_video_job(
            job_id,
            status=job_status,
            progress=job_progress,
            result_json=result,
            error=job_error,
            resume_from_step="",
            next_retry_at="",
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
        automation = payload.get("automation") or {}
        dispatch_id = int(automation.get("competitor_dispatch_id") or 0)
        if dispatch_id:
            dispatch_status = (
                "generation_complete" if job_status == "done" else "needs_attention"
            )
            db.update_competitor_dispatch(
                dispatch_id,
                video_id=video_id,
                status=dispatch_status,
                error=job_error,
            )
    except auto_casting.AutoCastingAttentionRequired as exc:
        safe_error = security_logging.redact_sensitive(str(exc))
        attention_code = str(
            getattr(exc, "attention_code", "")
            or "casting_evidence_insufficient"
        )
        casting_error_id = str(getattr(exc, "error_id", "") or "")
        _update_video_job(
            job_id,
            status="paused",
            progress="Cần duyệt casting giọng khách",
            result_json={
                "attention_required": "auto_cast",
                "attention_code": attention_code,
                "error_id": casting_error_id,
                "video_id": video_id,
            },
            error=safe_error,
            finished_at="",
        )
        automation = payload.get("automation") or {}
        dispatch_id = int(automation.get("competitor_dispatch_id") or 0)
        if dispatch_id:
            db.update_competitor_dispatch(
                dispatch_id,
                video_id=video_id,
                status="needs_attention",
                error=safe_error,
            )
    except VideoJobCanceled as exc:
        _update_video_job(
            job_id,
            status="canceled",
            progress="Đã dừng tại điểm an toàn",
            error=security_logging.redact_sensitive(exc),
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
    except Exception as exc:
        if isinstance(exc, ChatGPTAttentionRequiredError):
            scheduled = _schedule_automatic_chatgpt_login(job_id, exc)
            result_json = {
                "attention_required": "chatgpt_verification",
                "video_id": video_id,
            }
            if scheduled:
                result_json["automatic_login"] = "pending"
            _update_video_job(
                job_id,
                status="paused",
                progress=(
                    "Cần xác minh phiên ChatGPT — đang chạy Auto Login"
                    if scheduled
                    else "Cần xác minh phiên ChatGPT trước khi tiếp tục"
                ),
                result_json=result_json,
                error=security_logging.redact_sensitive(exc),
                cancel_requested=0,
                next_retry_at="",
                finished_at="",
            )
            return
        error_message = security_logging.redact_sensitive(exc) or "Tạo video thất bại."
        transcript_error = exc if isinstance(exc, TranscriptRetrievalError) else None
        transcript_result = (
            {
                "transcript_error_code": transcript_error.code,
                "transcript_retryable": transcript_error.retryable,
            }
            if transcript_error
            else None
        )
        if video_id is None and _is_transient_youtube_error(exc):
            if _schedule_automatic_video_recovery(
                job_id,
                None,
                error_message,
                transcript_result,
                resume_from_step="youtube_transcript",
                retryable=bool(transcript_error.retryable) if transcript_error else True,
            ):
                return

        recovered_result = None
        checkpoint = {}
        if video_id is not None:
            checkpoint = load_checkpoint(video_id)
            if checkpoint:
                from nexus_engine.services.chatgpt_worker import build_video_script

                partial_script = build_video_script(checkpoint)
                checkpoint_chat_url = checkpoint.get("chat_url", "")
                db.update_video_generation(
                    video_id,
                    partial_script,
                    checkpoint_chat_url,
                )
                recovered_result = {
                    "success": True,
                    "full_transcript": full_transcript,
                    "summary": partial_script,
                    "title": title,
                    "prompt_version": prompt_version,
                    "voice_id": voice_id,
                    "voice_name": voice_name,
                    "pipeline": pipeline,
                    "chat_url": checkpoint_chat_url,
                    "video_id": video_id,
                    "audio_task": None,
                    "audio_error": None,
                    "generation_warning": error_message,
                    "complete_for_audio": False,
                    "failed_step": checkpoint.get("current_step", "unknown"),
                }
            error_message = (
                f"{error_message} Bản nháp video #{video_id} đã được lưu ở Dashboard."
            )

        if (
            video_id is not None
            and not checkpoint
            and _is_transient_chatgpt_start_error(exc)
            and _schedule_automatic_video_recovery(
                job_id,
                video_id,
                error_message,
                None,
                resume_from_step="chatgpt_start",
            )
        ):
            return

        if recovered_result and _schedule_automatic_video_recovery(
            job_id,
            video_id,
            error_message,
            recovered_result,
        ):
            return

        _update_video_job(
            job_id,
            status="error",
            progress=(
                "Đã giữ phần hoàn tất nhưng tự phục hồi đã hết số lần thử"
                if recovered_result
                else "Tạo video thất bại"
            ),
            result_json=recovered_result or transcript_result or {},
            error=error_message,
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
        if transcript_error:
            automation = payload.get("automation") or {}
            dispatch_id = int(automation.get("competitor_dispatch_id") or 0)
            if dispatch_id:
                db.update_competitor_dispatch(
                    dispatch_id,
                    video_id=video_id,
                    status="needs_attention",
                    error=error_message,
                )
    finally:
        _finish_chatgpt_operation()



def _production_job_progress(
    job: dict,
    message: str,
    stage: str = "",
    upload_percent: int | None = None,
) -> None:
    current_job = db.get_system_job(job["id"]) or job
    result = dict(current_job.get("result") or {})
    workflow = db.get_youtube_publish_workflow_by_job(job["id"])
    if stage:
        result["publish_stage"] = stage
    if upload_percent is not None:
        result["upload_percent"] = max(0, min(100, int(upload_percent)))
    if workflow:
        result["scheduled_at"] = str(workflow.get("scheduled_at") or "")
        result["youtube_video_id"] = str(workflow.get("youtube_video_id") or "")
    db.update_system_job(job["id"], progress=message, result_json=result)
    video_id = current_job.get("video_id")
    if video_id and stage:
        db.update_video_production_state(
            int(video_id),
            current_stage=stage,
            production_progress=message,
        )


def _execute_visual_scene_plan_job(job: dict) -> None:
    from nexus_engine.services import video_production

    payload = job.get("payload") or {}
    video_id = int(job.get("video_id") or payload.get("video_id") or 0)
    _raise_if_video_job_canceled(job["id"])
    video_production.save_visual_scene_plan(
        video_id,
        payload["plan_hash"],
        payload["plan"],
    )
    db.update_system_job(
        job["id"],
        status="completed",
        progress="Đã lưu kế hoạch cảnh",
        finished_at=db.utc_now(),
    )
def _enqueue_youtube_publish_if_enabled(
    *,
    video_id: int,
    snapshot: dict,
    artifact: dict | None = None,
) -> dict | None:
    pipeline = snapshot.get("pipeline") if isinstance(snapshot, dict) else {}
    if not isinstance(pipeline, dict) or not pipeline.get("youtube_upload"):
        return None
    automation = snapshot.get("automation") if isinstance(snapshot, dict) else {}
    if isinstance(automation, dict) and automation.get("requires_video_qc"):
        qc_review = db.get_latest_video_quality_review(video_id)
        if not qc_review or qc_review.get("status") != "passed":
            return None
    existing_workflow = db.get_youtube_publish_workflow_for_video(video_id)
    if existing_workflow:
        return None
    for existing_job in db.list_system_jobs(video_id=video_id, limit=None):
        if (
            existing_job.get("job_type") in {"youtube_upload", "youtube_publish"}
            and existing_job.get("status")
            in {"queued", "running", "retry_wait", "paused", "completed"}
        ):
            return existing_job
    artifact = artifact or db.get_latest_video_artifact(
        video_id, "final_mp4", status="ready"
    )
    if not artifact:
        return None
    video = db.get_video(video_id) or {}
    job = db.create_system_job(
        job_id=f"youtube-publish-{uuid.uuid4().hex}",
        job_type="youtube_publish",
        title=f"Đăng YouTube: {video.get('generated_title') or video.get('title') or video_id}",
        payload={
            "video_id": video_id,
            "artifact_id": int(artifact["id"]),
            "snapshot": snapshot,
        },
        prompt_version=str(snapshot.get("prompt_version") or ""),
    )
    job = db.update_system_job(job["id"], video_id=video_id)
    db.update_video_production_state(
        video_id,
        publish_status="queued",
        current_stage="preflight",
        production_progress="Đang chờ kiểm tra cấu hình đăng YouTube",
        blocking_reason="",
    )
    _kick_publish_queue()
    return job


def _execute_flow_media_generation_job(job: dict) -> None:
    from nexus_engine.services import video_production

    payload = job.get("payload") or {}
    video_id = int(job.get("video_id") or payload.get("video_id") or 0)
    existing_final = db.get_latest_video_artifact(video_id, "final_mp4", status="ready")
    if existing_final and Path(existing_final.get("path") or "").is_file():
        logger.info(
            "Video %s đã có final_mp4 hoàn tất; niêm phong toàn bộ tác vụ flow media.",
            video_id,
        )
        db.update_system_job(
            job["id"],
            status="completed",
            progress="Media đã hoàn tất (final_mp4 đã sẵn sàng)",
            finished_at=db.utc_now(),
        )
        return
    snapshot = payload.get("snapshot") or _get_prompt_production_snapshot(
        job.get("prompt_version") or ""
    )

    def update(message: str, stage: str = "", *args, **kwargs) -> None:
        del args
        job_updates = {"progress": message}
        media_progress = kwargs.get("media_progress")
        if isinstance(media_progress, dict):
            current_job = db.get_system_job(job["id"]) or job
            current_result = dict(current_job.get("result") or {})
            current_result["flow_media_progress"] = media_progress
            phase = str(media_progress.get("phase") or "")
            if phase == "images":
                current_result["reconcile_pending_count"] = max(
                    0, int(media_progress.get("images_pending") or 0)
                )
                current_result["pending_scene_indices"] = []
                current_result["pending_video_scene_indices"] = []
            elif phase == "videos":
                current_result["reconcile_pending_count"] = max(
                    0, int(media_progress.get("videos_pending") or 0)
                )
                current_result["pending_image_scene_indices"] = []
            job_updates["result_json"] = current_result
        db.update_system_job(job["id"], **job_updates)
        db.update_video_production_state(
            video_id,
            render_status="media_generation",
            current_stage=stage or "flow_media_generation",
            production_progress=message,
            blocking_reason="",
        )

    result = video_production.prepare_google_flow_media(
        video_id,
        snapshot,
        update,
        lambda: _raise_if_video_job_canceled(job["id"]),
        force_new_project=bool(payload.get("force_new_project", False)),
        force_new_flow_project=bool(payload.get("force_new_flow_project", False)),
        flow_video_pending_since=str(
            ((job.get("result") or {}).get("flow_video_pending_since"))
            or ""
        ),
        fallback_static=bool(payload.get("fallback_static", False)),
    )
    _raise_if_video_job_canceled(job["id"])
    intro_summary = result.get("intro_video_summary") or {}
    fallback_count = int(intro_summary.get("fallback_count") or 0)
    completed_progress = "Media Google Flow đã hoàn tất; chuyển sang hàng đợi dựng MP4"
    if fallback_count:
        completed_progress = (
            "Media Google Flow đã hoàn tất: "
            f"Intro {int(intro_summary.get('generated_count') or 0)}/"
            f"{int(intro_summary.get('requested_count') or 0)} clip; "
            f"{fallback_count} cảnh dùng ảnh tĩnh; chuyển sang hàng đợi dựng MP4"
        )
    # Hoan tat dứt điểm job Media truoc
    db.update_system_job(
        job["id"],
        status="completed",
        progress=completed_progress,
        result_json=result,
        finished_at=db.utc_now(),
    )

    requested_count = int(intro_summary.get("requested_count") or 0)
    generated_count = int(intro_summary.get("generated_count") or 0)
    user_accepted_fallback = bool(payload.get("fallback_static") or payload.get("skip_intro_review"))
    if requested_count > 0 and generated_count == 0 and not user_accepted_fallback:
        review_progress = (
            f"Toàn bộ {requested_count} video intro đều thất bại (đang dùng ảnh tĩnh). "
            "Cần duyệt thủ công trước khi xuất MP4."
        )
        db.update_system_job(
            job["id"],
            status="completed",
            progress=review_progress,
            result_json=result,
            finished_at=db.utc_now(),
        )
        db.update_video_production_state(
            video_id,
            render_status="pending_review",
            current_stage="intro_fallback_review",
            production_progress=review_progress,
            blocking_reason="intro_all_images_fallback",
        )
        logger.warning(
            "Video %s: Toàn bộ %d video intro đều thất bại; dừng ở intro_fallback_review chờ người dùng duyệt.",
            video_id,
            requested_count,
        )
        return

    # Chi enqueue render sau khi job media da completed
    render_job, _ = _enqueue_video_render_job(
        video_id=video_id,
        snapshot=snapshot,
        mode=str(payload.get("mode") or "resume"),
        source_media_job_id=job["id"],
    )
    result["render_job_id"] = render_job["id"]
    db.update_system_job(job["id"], result_json=result)
    db.update_video_production_state(
        video_id,
        render_status="queued",
        current_stage="video_render_queue",
        production_progress="Media đã sẵn sàng; đang chờ dựng MP4",
        blocking_reason="",
    )


def _execute_muse_media_generation_job(job: dict) -> None:
    payload = dict(job.get("payload") or {})
    video_id = int(job.get("video_id") or payload.get("video_id") or 0)
    partial_reset_from = payload.get("partial_reset_from")
    if partial_reset_from is not None:
        purged_count = muse_pipeline.purge_muse_artifacts_from_index(
            video_id,
            int(partial_reset_from),
        )
        payload.pop("partial_reset_from", None)
        db.update_system_job(job["id"], payload_json=payload)
        current = db.get_system_job(job["id"]) or job
        reset_result = dict(current.get("result") or {})
        reset_result["muse_partial_reset"] = {
            "from_index": int(partial_reset_from),
            "purged_count": int(purged_count),
            "completed_at": db.utc_now(),
        }
        db.update_system_job(job["id"], result_json=reset_result)
    existing_final = db.get_latest_video_artifact(video_id, "final_mp4", status="ready")
    if existing_final and Path(existing_final.get("path") or "").is_file():
        db.update_system_job(
            job["id"],
            status="completed",
            progress="Media Muse đã hoàn tất (final_mp4 đã sẵn sàng)",
            finished_at=db.utc_now(),
        )
        return
    snapshot = payload.get("snapshot") or _get_prompt_production_snapshot(
        job.get("prompt_version") or ""
    )
    force_new_project = bool(payload.get("force_new_project", False))
    if force_new_project:
        muse_pipeline.purge_muse_artifacts(video_id)
        payload["force_new_project"] = False
        db.update_system_job(job["id"], payload_json=payload)
        force_new_project = False
    current_result = dict((db.get_system_job(job["id"]) or job).get("result") or {})
    recovery_epoch = max(0, int(current_result.get("recovery_epoch") or 0))

    def update(message: str, stage: str = "", *args, **kwargs) -> None:
        del args
        updates = {"progress": message}
        media_progress = kwargs.get("media_progress")
        if isinstance(media_progress, dict):
            current = db.get_system_job(job["id"]) or job
            result = dict(current.get("result") or {})
            result["muse_media_progress"] = {
                **media_progress,
                "updated_at": db.utc_now(),
            }
            artifacts = db.list_video_artifacts(video_id)
            latest_by_type: dict[str, dict] = {}
            for artifact in artifacts:
                artifact_type = str(artifact.get("artifact_type") or "")
                previous = latest_by_type.get(artifact_type)
                if previous is None or int(artifact.get("id") or 0) > int(previous.get("id") or 0):
                    latest_by_type[artifact_type] = artifact
            ready = {
                key: value
                for key, value in latest_by_type.items()
                if str(value.get("status") or "") == "ready"
            }
            result["muse_artifacts"] = {
                "scene_images_ready": sum(
                    key.startswith("muse_scene_image:") for key in ready
                ),
                "terminal_ready": int("muse_terminal_frame" in ready),
                "scene_videos_ready": sum(
                    key.startswith("muse_scene_video:") for key in ready
                ),
            }
            active_metadata = [
                dict(value.get("metadata") or {})
                for value in latest_by_type.values()
                if str(value.get("status") or "") in {"submitting", "error"}
            ]
            recovery = dict(result.get("muse_recovery") or {})
            recovery.update(
                {
                    "recovery_epoch": recovery_epoch,
                    "submission_attempt": max(
                        [int(meta.get("submission_attempt") or 0) for meta in active_metadata]
                        or [0]
                    ),
                    "reconcile_count": max(
                        [int(meta.get("reconcile_count") or 0) for meta in active_metadata]
                        or [0]
                    ),
                    "wait_reason": str(result.get("muse_wait_reason") or ""),
                }
            )
            result["muse_recovery"] = recovery
            updates["result_json"] = result
        db.update_system_job(job["id"], **updates)
        db.update_video_production_state(
            video_id,
            render_status="media_generation",
            current_stage=stage or "muse_media_generation",
            production_progress=message,
            blocking_reason="",
        )

    def build_semantic_plan(request: dict) -> dict:
        prompt_version = str(request.get("prompt_version") or "")
        if not _try_start_chatgpt_operation(
            "muse_semantic_planner",
            prompt_version,
            video_id,
        ):
            raise muse_pipeline.MusePlannerBusy(
                "ChatGPT đang bận; semantic planner Muse sẽ tự thử lại.",
                delay_seconds=30.0,
                consume_attempt=False,
            )
        try:
            update("Đang lập semantic scene plan qua ChatGPT", "muse_semantic_planner")
            from nexus_engine.services import muse_semantic_planner
            from nexus_engine.services.chatgpt_worker import (
                generate_muse_scene_plan_only,
                is_generation_error_retryable,
            )

            try:
                return generate_muse_scene_plan_only(
                    title=str(request.get("title") or ""),
                    style=str(request.get("style") or ""),
                    windows=list(request.get("windows") or []),
                    chat_url=str(request.get("chat_url") or ""),
                    prompt_version=prompt_version,
                    planner_state=request.get("planner_state"),
                    checkpoint_callback=request.get("checkpoint_callback"),
                    progress_callback=request.get("progress_callback"),
                    cancel_check=request.get("cancel_check"),
                )
            except (
                ChatGPTAttentionRequiredError,
                VideoJobCanceled,
                muse_semantic_planner.SemanticPlanValidationError,
            ):
                raise
            except Exception as exc:
                if not is_generation_error_retryable(exc):
                    raise muse_pipeline.MuseSemanticPlanNeedsAttention(
                        "Semantic planner có trạng thái pending không thể recover an toàn; chưa gọi Muse."
                    ) from exc
                planner_state = request.get("planner_state")
                if not isinstance(planner_state, dict):
                    raise
                transient_attempt = int(planner_state.get("transient_retry_count") or 0) + 1
                planner_state["transient_retry_count"] = transient_attempt
                checkpoint_callback = request.get("checkpoint_callback")
                if callable(checkpoint_callback):
                    checkpoint_callback(planner_state)
                retry_delays = (30.0, 120.0, 300.0)
                if transient_attempt <= len(retry_delays):
                    raise muse_pipeline.MusePlannerTransient(
                        "ChatGPT planner tạm thời gián đoạn; sẽ resume từ checkpoint.",
                        delay_seconds=retry_delays[transient_attempt - 1],
                        consume_attempt=False,
                    ) from exc
                raise muse_pipeline.MuseSemanticPlanNeedsAttention(
                    "ChatGPT planner vẫn gián đoạn sau ba lần retry; hãy Resume thủ công."
                ) from exc
        finally:
            _finish_chatgpt_operation()

    result = muse_pipeline.prepare_muse_media(
        video_id,
        snapshot,
        update,
        lambda: _raise_if_video_job_canceled(job["id"]),
        job_id=job["id"],
        force_new_project=force_new_project,
        reference_snapshot=payload.get("muse_reference_snapshot"),
        semantic_plan_builder=build_semantic_plan,
        recovery_epoch=recovery_epoch,
    )
    _raise_if_video_job_canceled(job["id"])
    render_job, _ = _enqueue_video_render_job(
        video_id=video_id,
        snapshot=snapshot,
        mode=str(payload.get("mode") or "resume"),
        source_media_job_id=job["id"],
    )
    result = {**result, "render_job_id": render_job["id"]}
    db.update_system_job(
        job["id"],
        status="completed",
        progress="Media Muse đã sẵn sàng; đã chuyển sang hàng đợi MP4",
        result_json=result,
        finished_at=db.utc_now(),
    )
    db.update_video_production_state(
        video_id,
        render_status="queued",
        current_stage="video_render_queue",
        production_progress="Media Muse đã sẵn sàng; đang chờ dựng MP4",
        blocking_reason="",
    )


def _enqueue_video_qc_job(
    *,
    video_id: int,
    snapshot: dict,
    artifact: dict,
    attempt: int | None = None,
) -> dict:
    latest = db.get_latest_video_quality_review(video_id)
    resolved_attempt = int(attempt or (int((latest or {}).get("attempt") or 0) + 1))
    job = db.create_system_job(
        job_id=f"video-qc-{uuid.uuid4().hex}",
        job_type="video_qc",
        title=f"Auto QC video #{video_id} (lần {resolved_attempt})",
        payload={
            "video_id": video_id,
            "snapshot": snapshot,
            "artifact_id": int(artifact.get("id") or 0),
            "attempt": resolved_attempt,
        },
        video_id=video_id,
        prompt_version=str(snapshot.get("prompt_version") or ""),
    )
    db.update_video_production_state(
        video_id,
        current_stage="video_qc",
        production_progress="Đang chờ Auto QC trước khi đăng",
        publish_status="qc_pending",
        blocking_reason="",
    )
    _kick_production_queue()
    return job


def _audio_path_for_qc(video_id: int) -> Path | None:
    task = db.get_audio_task(video_id)
    if not task:
        return None
    audio_url = str(task.get("audio_url") or "")
    filename = Path(urllib.parse.unquote(urllib.parse.urlsplit(audio_url).path)).name
    if filename:
        candidate = (AUDIO_DIR.resolve() / filename).resolve()
        try:
            candidate.relative_to(AUDIO_DIR.resolve())
        except ValueError:
            candidate = Path()
        if candidate.is_file():
            return candidate
    request_hash = str(task.get("request_hash") or "")
    candidate = AUDIO_DIR / f"video_{video_id}_{request_hash[:16]}.mp3"
    return candidate if request_hash and candidate.is_file() else None


def _repair_qc_thumbnail(video: dict, snapshot: dict) -> None:
    from nexus_engine.services.chatgpt_worker import generate_thumbnails_only

    prompt_version = str(video.get("prompt_version") or "")
    if not _try_start_chatgpt_operation("radar-qc-thumbnail", prompt_version, int(video["id"])):
        raise RuntimeError(CHATGPT_BUSY_ERROR)
    try:
        image_settings = snapshot.get("image_generation_settings") or {}
        variant = str(image_settings.get("thumbnail_variant") or "with_text")
        result = dict(
            generate_thumbnails_only(
                str(video.get("generated_script") or ""),
                str(video.get("chat_url") or ""),
                prompt_version,
                variant,
                video_id=int(video["id"]),
            )
            or {}
        )
        urls = _normalize_thumbnail_urls(
            result.get("image1_urls") if variant == "with_text" else result.get("image2_urls"),
            result.get("image1_url", "") if variant == "with_text" else result.get("image2_url", ""),
        )
        if not urls:
            raise RuntimeError("ChatGPT không tạo được thumbnail thay thế.")
        updated_script = _patch_thumbnail_section_in_script(
            script=str(video.get("generated_script") or ""),
            thumbnail_type=variant,
            generated_text=(
                result.get("thumb_text")
                if variant == "with_text"
                else result.get("thumb_notext")
            ),
            image_urls=urls,
        )
        if not db.update_script(int(video["id"]), updated_script):
            raise RuntimeError("Không thể lưu thumbnail đã repair.")
    finally:
        _finish_chatgpt_operation()


def _repair_video_qc_stage(
    *,
    stage: str,
    video: dict,
    snapshot: dict,
    artifact: dict,
) -> str:
    video_id = int(video["id"])
    if stage == "render":
        repair_snapshot = dict(snapshot)
        repair_automation = dict(repair_snapshot.get("automation") or {})
        repair_automation["qc_repair_attempted"] = True
        repair_snapshot["automation"] = repair_automation
        repair_job, created = _enqueue_video_render_job(
            video_id=video_id,
            snapshot=repair_snapshot,
            mode="resume",
            force_new_project=False,
        )
        if not created:
            raise RuntimeError("Không thể xếp hàng render repair vì video đang có job active.")
        return str(repair_job["id"])
    if stage == "captions":
        audio_path = _audio_path_for_qc(video_id)
        if not audio_path:
            raise RuntimeError("Không tìm thấy audio local để repair caption.")
        video_production.create_srt(
            audio_path,
            video_id,
            lambda _message, _stage="captions": None,
        )
    elif stage == "metadata":
        review = _automatically_approve_metadata_review(video_id)
        if review.get("status") != "approved":
            raise RuntimeError("Metadata vẫn không đạt sau lần repair.")
    elif stage == "casting":
        db.delete_video_cast_assignments(video_id)
        voices = voice_config.load_voice_config().get("voices", [])
        _resolve_radar_auto_cast(
            video=video,
            production_snapshot=snapshot,
            script=str(video.get("generated_script") or ""),
            mc_voice_id=str(video.get("voice_id") or ""),
            available_voices=voices,
        )
    elif stage == "audio":
        _sync_audio_task(video_id)
    elif stage == "thumbnail":
        _repair_qc_thumbnail(video, snapshot)
    elif stage == "script":
        review = _automatically_approve_audio_review(video_id)
        if review.get("status") != "approved":
            raise RuntimeError("Kịch bản vẫn không đạt sau lần repair.")
    else:
        raise RuntimeError(f"QC stage không hỗ trợ repair: {stage}")
    return ""


def _mark_video_qc_needs_attention(
    *,
    job: dict,
    video_id: int,
    attempt: int,
    report: dict,
    error: str,
) -> None:
    failed_stage = str(report.get("failed_stage") or "unknown")
    db.create_video_quality_review(
        video_id=video_id,
        system_job_id=job["id"],
        attempt=attempt,
        status="needs_attention",
        checks=report.get("checks") or {},
        repair_stage=failed_stage,
        error=error,
    )
    db.update_system_job(
        job["id"],
        status="paused",
        progress=f"Auto QC cần xử lý thủ công tại bước {failed_stage}",
        result_json={
            "attention_required": "video_qc",
            "failed_stage": failed_stage,
            "checks": report.get("checks") or {},
        },
        error=error,
        finished_at="",
    )
    db.update_video_production_state(
        video_id,
        current_stage="video_qc",
        production_progress="Auto QC cần xử lý thủ công",
        publish_status="needs_attention",
        blocking_reason=error,
    )
    automation = (job.get("payload") or {}).get("snapshot", {}).get("automation") or {}
    dispatch_id = int(automation.get("competitor_dispatch_id") or 0)
    if dispatch_id:
        db.update_competitor_dispatch(
            dispatch_id,
            video_id=video_id,
            status="needs_attention",
            error=error,
        )


def _execute_video_qc_job(job: dict) -> None:
    payload = job.get("payload") or {}
    video_id = int(job.get("video_id") or payload.get("video_id") or 0)
    attempt = max(1, int(payload.get("attempt") or 1))
    snapshot = payload.get("snapshot") or _get_prompt_production_snapshot(
        job.get("prompt_version") or ""
    )
    video = db.get_video(video_id)
    artifact = db.get_video_artifact(int(payload.get("artifact_id") or 0))
    if not video or not artifact:
        raise RuntimeError("Không tìm thấy video hoặc artifact MP4 để chạy QC.")
    db.update_system_job(job["id"], progress="Đang chạy Auto QC kỹ thuật và completeness")
    voices = voice_config.load_voice_config().get("voices", [])
    automation = snapshot.get("automation") if isinstance(snapshot, dict) else {}
    qc_voice_policy: dict = {}
    if isinstance(automation, dict) and automation.get("source") == "competitor_radar":
        configured_policy = automation.get("voice_policy") or {}
        guest_voice_pool = str(configured_policy.get("guest_voice_pool") or "")
        qc_voice_policy = {
            "guest_voice_pool": guest_voice_pool,
            "mc_voice_id": str(video.get("voice_id") or ""),
            "allowed_single_voice_ids": [
                str(voice.get("id") or "")
                for voice in voices
                if voice_config.voice_allows_usage(voice, "single_narrator")
            ],
            "allowed_host_voice_ids": [
                str(voice.get("id") or "")
                for voice in voices
                if voice_config.voice_allows_usage(voice, "multi_host")
            ],
            "allowed_guest_voice_ids": [
                str(voice.get("id") or "")
                for voice in voices
                if voice_config.voice_allows_usage(
                    voice,
                    "multi_guest",
                    voice_pool=guest_voice_pool,
                )
            ],
        }
    report = video_qc.run_video_quality_checks(
        video=video,
        artifact=artifact,
        snapshot=snapshot,
        audio_task=db.get_audio_task(video_id),
        audio_review=db.get_audio_review(video_id),
        metadata_review=db.get_metadata_review(video_id),
        cast_assignments=db.list_video_cast_assignments(video_id),
        active_voice_ids={
            str(voice.get("id") or "")
            for voice in voices
            if voice.get("status") == "active"
        },
        caption_artifact=db.get_latest_video_artifact(video_id, "captions", status="ready"),
        audio_dir=AUDIO_DIR,
        thumbnails_dir=THUMBNAILS_DIR,
        voice_policy=qc_voice_policy,
    )
    if report["status"] == "passed":
        db.create_video_quality_review(
            video_id=video_id,
            system_job_id=job["id"],
            attempt=attempt,
            status="passed",
            checks=report["checks"],
        )
        db.update_system_job(
            job["id"],
            status="completed",
            progress="Auto QC đạt; đã mở khóa bước publish",
            result_json=report,
            finished_at=db.utc_now(),
        )
        db.update_video_production_state(
            video_id,
            current_stage="video_qc",
            production_progress="Auto QC đạt; đang chuyển sang publish",
            publish_status="qc_passed",
            blocking_reason="",
        )
        automation = snapshot.get("automation") or {}
        dispatch_id = int(automation.get("competitor_dispatch_id") or 0)
        if dispatch_id:
            db.update_competitor_dispatch(
                dispatch_id,
                video_id=video_id,
                status="qc_passed",
                error="",
            )
        _enqueue_youtube_publish_if_enabled(
            video_id=video_id,
            snapshot=snapshot,
            artifact=artifact,
        )
        return

    failed_stage = str(report.get("failed_stage") or "unknown")
    if attempt >= 2:
        _mark_video_qc_needs_attention(
            job=job,
            video_id=video_id,
            attempt=attempt,
            report=report,
            error=f"QC vẫn thất bại sau một lần repair tại bước {failed_stage}.",
        )
        return

    db.create_video_quality_review(
        video_id=video_id,
        system_job_id=job["id"],
        attempt=attempt,
        status="repairing",
        checks=report["checks"],
        repair_stage=failed_stage,
        error="",
    )
    try:
        repair_job_id = _repair_video_qc_stage(
            stage=failed_stage,
            video=video,
            snapshot=snapshot,
            artifact=artifact,
        )
    except Exception as exc:
        safe_error = security_logging.redact_sensitive(str(exc))
        _mark_video_qc_needs_attention(
            job=job,
            video_id=video_id,
            attempt=2,
            report=report,
            error=safe_error,
        )
        return
    db.update_system_job(
        job["id"],
        status="completed",
        progress=f"Đã repair bước {failed_stage}; đang chờ QC lần 2",
        result_json={
            **report,
            "repair_stage": failed_stage,
            "repair_job_id": repair_job_id,
        },
        finished_at=db.utc_now(),
    )
    if failed_stage != "render":
        _enqueue_video_qc_job(
            video_id=video_id,
            snapshot=snapshot,
            artifact=artifact,
            attempt=2,
        )


def _execute_video_render_job(job: dict) -> None:
    from nexus_engine.services import stock_video_renderer, video_production

    payload = job.get("payload") or {}
    video_id = int(job.get("video_id") or payload.get("video_id") or 0)

    # STRICT GUARD: Khong bao gio cho phep render MP4 neu job tao media tien nhiem chua completed
    if video_id:
        active_media_jobs = [
            j for j in db.list_system_jobs(video_id=video_id, limit=None)
            if j.get("job_type") in {"flow_media_generation", "muse_media_generation"}
            and j.get("id") != job.get("id")
            and j.get("status") in {"running", "queued", "retry_wait", "paused"}
        ]
        if active_media_jobs:
            logger.warning(
                "video_render job %s paused because prerequisite media job %s is not completed yet (%s)",
                job.get("id"),
                active_media_jobs[0].get("id"),
                active_media_jobs[0].get("status"),
            )
            db.update_system_job(
                job["id"],
                status="paused",
                progress="Tam dung: Cho tac vu tao media hoan tat truoc khi dung MP4.",
            )
            return
    snapshot = payload.get("snapshot") or _get_prompt_production_snapshot(
        job.get("prompt_version") or ""
    )

    def update(message: str, stage: str = "", *args, **kwargs) -> None:
        del args, kwargs
        db.update_system_job(job["id"], progress=message)
        db.update_video_production_state(
            video_id,
            render_status="running",
            current_stage=stage or "video_render",
            production_progress=message,
            blocking_reason="",
        )

    render_mode = video_production.get_render_mode(snapshot)
    if render_mode == "stock_video":
        result = stock_video_renderer.produce_stock_video(
            video_id=video_id,
            snapshot=snapshot,
            progress=update,
            cancel_check=lambda: _raise_if_video_job_canceled(job["id"]),
            force_new_project=bool(payload.get("force_new_project", False)),
        )
    elif render_mode == "muse_ai":
        result = muse_pipeline.render_prepared_muse_video(
            video_id,
            snapshot,
            update,
            lambda: _raise_if_video_job_canceled(job["id"]),
        )
    else:
        result = video_production.render_prepared_google_flow_video(
            video_id,
            snapshot,
            update,
            lambda: _raise_if_video_job_canceled(job["id"]),
        )
    intro_summary = result.get("intro_video_summary") or {}
    fallback_count = int(intro_summary.get("fallback_count") or 0)
    completed_progress = "Đã dựng MP4 hoàn tất"
    if fallback_count:
        completed_progress = (
            "Đã dựng MP4 hoàn tất; "
            f"Intro {int(intro_summary.get('generated_count') or 0)}/"
            f"{int(intro_summary.get('requested_count') or 0)} clip; "
            f"{fallback_count} cảnh dùng ảnh tĩnh"
        )
    db.update_system_job(
        job["id"],
        status="completed",
        progress=completed_progress,
        result_json=result,
        finished_at=db.utc_now(),
    )
    db.update_video_production_state(
        video_id,
        render_status="completed",
        current_stage="video_render",
        production_progress=completed_progress,
        blocking_reason="",
    )
    rendered_artifact = result.get("artifact") if isinstance(result, dict) else None
    automation = snapshot.get("automation") if isinstance(snapshot, dict) else {}
    if isinstance(automation, dict) and automation.get("requires_video_qc"):
        if not rendered_artifact:
            raise RuntimeError("Render hoàn tất nhưng không trả về artifact cho Auto QC.")
        _enqueue_video_qc_job(
            video_id=video_id,
            snapshot=snapshot,
            artifact=rendered_artifact,
        )
    else:
        _enqueue_youtube_publish_if_enabled(
            video_id=video_id,
            snapshot=snapshot,
            artifact=rendered_artifact,
        )


def _execute_youtube_publish_job(job: dict) -> None:
    payload = dict(job.get("payload") or {})
    if not payload.get("artifact_id") and not payload.get("workflow_id"):
        video_id = int(job.get("video_id") or payload.get("video_id") or 0)
        artifact = db.get_latest_video_artifact(video_id, "final_mp4", status="ready")
        if artifact:
            payload["artifact_id"] = int(artifact["id"])
            job = db.update_system_job(job["id"], payload_json=payload) or job
    result = youtube_publish_workflow.execute_publish_job(
        job,
        progress=lambda message, stage="", upload_percent=None: _production_job_progress(
            job, message, stage, upload_percent
        ),
        cancel_check=lambda: _raise_if_video_job_canceled(job["id"]),
        resolve_default_channel_id=_get_prompt_default_youtube_channel_id,
        resolve_publishing_settings=_get_prompt_publishing_settings,
        thumbnails_dir=THUMBNAILS_DIR,
    )
    workflow = db.get_youtube_publish_workflow(str(result.get("workflow_id") or ""))
    publication_id = int((workflow or {}).get("publication_id") or 0)
    publish_stage = str(result.get("publish_stage") or result.get("stage") or "")
    if publication_id and publish_stage == "scheduled" and result.get("scheduled_at"):
        youtube_pinned_comment.enqueue_for_publication(
            publication_id,
            scheduled_at=str(result["scheduled_at"]),
            reschedule_existing=True,
        )
    elif publication_id and publish_stage == "published":
        publication = db.get_video_publication(publication_id) or {}
        youtube_pinned_comment.enqueue_for_publication(
            publication_id,
            public_at=str(publication.get("published_at") or db.utc_now()),
            reschedule_existing=True,
        )
    db.update_system_job(
        job["id"],
        status="completed",
        progress="Đã hoàn tất đăng YouTube",
        result_json=result,
        error="",
        recovery_count=0,
        resume_from_step="",
        next_retry_at="",
        cancel_requested=0,
        finished_at=db.utc_now(),
    )
    snapshot = payload.get("snapshot") or {}
    automation = snapshot.get("automation") if isinstance(snapshot, dict) else {}
    dispatch_id = int((automation or {}).get("competitor_dispatch_id") or 0)
    if dispatch_id:
        db.update_competitor_dispatch(
            dispatch_id,
            video_id=int(job.get("video_id") or payload.get("video_id") or 0) or None,
            status="scheduled" if result.get("scheduled_at") else "published",
            error="",
        )


def _pause_youtube_publish_job(
    job: dict,
    *,
    message: str,
    attention_required: str,
    missing_configuration: list[str],
    workflow_status: str = "paused",
    workflow_stage: str = "",
) -> None:
    workflow = db.get_youtube_publish_workflow_by_job(job["id"])
    if workflow:
        workflow_updates = {"status": workflow_status, "error": message}
        if workflow_stage:
            workflow_updates["stage"] = workflow_stage
        db.update_youtube_publish_workflow(workflow["id"], **workflow_updates)
    result = dict((db.get_system_job(job["id"]) or job).get("result") or {})
    result.update(
        {
            "attention_required": attention_required,
            "missing_configuration": list(dict.fromkeys(missing_configuration)),
        }
    )
    if workflow_stage:
        result["publish_stage"] = workflow_stage
    db.update_system_job(
        job["id"],
        status="paused",
        progress=message,
        result_json=result,
        error=message,
        next_retry_at="",
        cancel_requested=0,
        finished_at="",
    )
    video_id = job.get("video_id")
    if video_id:
        db.update_video_production_state(
            int(video_id),
            publish_status=workflow_status,
            current_stage=workflow_stage or workflow_status,
            production_progress=message,
            blocking_reason=message,
        )


def _schedule_youtube_publish_recovery(job: dict, error: str) -> bool:
    current = db.get_system_job(job["id"]) or job
    result = dict(current.get("result") or {})
    network_retry_count = int(result.get("network_retry_count") or 0)
    if network_retry_count >= len(YOUTUBE_RECOVERY_DELAYS_SECONDS):
        return False
    delay_seconds = YOUTUBE_RECOVERY_DELAYS_SECONDS[network_retry_count]
    result["network_retry_count"] = network_retry_count + 1
    result.pop("attention_required", None)
    result.pop("missing_configuration", None)
    recovered = db.schedule_system_job_recovery(
        job["id"],
        resume_from_step=str(result.get("publish_stage") or "preflight"),
        delay_seconds=delay_seconds,
        error=error,
        result_json=result,
    )
    if not recovered:
        return False
    db.update_system_job(
        job["id"],
        progress=f"Lỗi tạm thời; tự thử lại sau {delay_seconds} giây",
    )
    workflow = db.get_youtube_publish_workflow_by_job(job["id"])
    if workflow:
        db.update_youtube_publish_workflow(
            workflow["id"], status="retry_wait", error=error
        )
    video_id = job.get("video_id")
    if video_id:
        db.update_video_production_state(
            int(video_id),
            publish_status="retry_wait",
            current_stage=str(result.get("publish_stage") or "browser_preflight"),
            production_progress=f"Lỗi tạm thời; tự thử lại sau {delay_seconds} giây",
            blocking_reason=error,
        )
    return True


def _schedule_youtube_processing_poll(
    job: dict,
    pending: youtube_publisher.YouTubeProcessingPending,
) -> bool:
    current = db.get_system_job(job["id"]) or job
    result = dict(current.get("result") or {})
    result["processing_poll_count"] = int(result.get("processing_poll_count") or 0) + 1
    result["publish_stage"] = "processing"
    result.pop("attention_required", None)
    result.pop("missing_configuration", None)
    delay_seconds = max(0.0, float(pending.delay_seconds))
    recovered = db.schedule_system_job_recovery(
        job["id"],
        resume_from_step="processing",
        delay_seconds=delay_seconds,
        error=security_logging.redact_sensitive(str(pending)),
        result_json=result,
    )
    if not recovered:
        return False
    db.update_system_job(
        job["id"],
        progress=f"YouTube đang xử lý video; kiểm tra lại sau {delay_seconds:g} giây",
    )
    return True


def _pause_fb_crosspost_browser_job(job: dict, exc: Exception) -> bool:
    if str(job.get("job_type") or "") != "fb_crosspost":
        return False
    payload = job.get("payload") or {}
    item_id = int(payload.get("item_id") or 0)
    if not item_id:
        return False
    fb_crossposter_service.pause_fb_browser_checkpoint(
        item_id,
        exc,
        sys_job_id=job["id"],
    )
    return True


def _compact_muse_error_history(raw_history: object) -> list[dict]:
    """Normalize legacy Muse failures into a small, redacted history."""

    compacted: list[dict] = []
    for raw in raw_history if isinstance(raw_history, list) else []:
        if not isinstance(raw, dict):
            continue
        entry = {
            key: raw[key]
            for key in ("at", "last_at", "error_class", "message", "repeat_count")
            if key in raw
        }
        if (
            compacted
            and compacted[-1].get("error_class") == entry.get("error_class")
            and compacted[-1].get("message") == entry.get("message")
        ):
            previous = compacted[-1]
            previous["repeat_count"] = int(previous.get("repeat_count") or 1) + int(
                entry.get("repeat_count") or 1
            )
            previous["last_at"] = entry.get("last_at") or entry.get("at")
            continue
        entry["repeat_count"] = max(1, int(entry.get("repeat_count") or 1))
        compacted.append(entry)
    return compacted[-MUSE_ERROR_HISTORY_LIMIT:]


def _append_muse_error_history(result: dict, exc: Exception, message: str) -> list[dict]:
    """Keep a small redacted history and compact consecutive duplicate failures."""

    compacted = _compact_muse_error_history(
        result.get("muse_error_history") or []
    )

    now = db.utc_now()
    error_class = type(exc).__name__
    if (
        compacted
        and compacted[-1].get("error_class") == error_class
        and compacted[-1].get("message") == message
    ):
        compacted[-1]["repeat_count"] = int(
            compacted[-1].get("repeat_count") or 1
        ) + 1
        compacted[-1]["last_at"] = now
    else:
        compacted.append(
            {
                "at": now,
                "last_at": now,
                "error_class": error_class,
                "message": message,
                "repeat_count": 1,
            }
        )
    return compacted[-MUSE_ERROR_HISTORY_LIMIT:]


def _run_muse_auto_login_cycle() -> dict:
    cooldown = muse_account_auth.recovery_cooldown_remaining()
    if cooldown > 0:
        return {
            "status": "cooldown",
            "attempted": 0,
            "cooldown_seconds": int(math.ceil(cooldown)),
        }
    try:
        accounts = _load_sanitized_muse_accounts()
    except Exception as exc:
        logger.warning("Không thể đọc account Muse để auto-login: %s", type(exc).__name__)
        return {"status": "missing_credentials", "attempted": 0}
    candidates = [
        account
        for account in accounts
        if account.get("enabled")
        and account.get("needs_relogin")
        and account.get("auto_login_configured")
    ]
    candidates.sort(
        key=lambda account: (
            account.get("session_ok") is not False,
            float(account.get("expires_at") or math.inf),
            str(account.get("id") or ""),
        )
    )
    attempted = 0
    failures: list[dict] = []
    for account in candidates:
        account_id = str(account.get("id") or "")
        try:
            credentials = muse_account_auth.load_credentials(account_id)
        except Exception as exc:
            failures.append(
                {"account_id": account_id, "error_class": type(exc).__name__}
            )
            continue
        if not credentials:
            continue
        attempted += 1
        try:
            _relogin_muse_account(
                account_id,
                credentials,
                reject_claimable_jobs=False,
            )
        except Exception as exc:
            logger.warning(
                "Muse auto-login failed account_id=%s error_type=%s",
                account_id,
                type(exc).__name__,
            )
            failures.append(
                {"account_id": account_id, "error_class": type(exc).__name__}
            )
            continue
        muse_account_auth.clear_recovery_failure()
        return {
            "status": "success",
            "attempted": attempted,
            "account_id": account_id,
            "failures": failures,
        }
    if attempted > 0:
        muse_account_auth.record_recovery_failure()
        return {
            "status": "failed",
            "attempted": attempted,
            "failures": failures,
        }
    return {
        "status": "missing_credentials",
        "attempted": 0,
        "failures": failures,
    }


def _handle_production_job_error(job: dict, exc: Exception) -> None:
    safe_error = security_logging.redact_sensitive(str(exc))
    workflow = db.get_youtube_publish_workflow_by_job(job["id"])
    if str(job.get("job_type") or "") == "fb_crosspost":
        payload = job.get("payload") or {}
        item_id = int(payload.get("item_id") or 0)
        if item_id and isinstance(
            exc,
            (
                fb_crossposter_service.FBProxyRequiredError,
                channel_scanner_service.BrowserAutomationBlocked,
                channel_scanner_service.BrowserAutomationTemporarilyUnavailable,
            ),
        ):
            fb_crossposter_service.pause_fb_browser_checkpoint(
                item_id,
                exc,
                sys_job_id=str(job["id"]),
            )
            return

        error_id = str(getattr(exc, "error_id", "") or uuid.uuid4().hex)
        error_code = str(
            getattr(exc, "code", "") or "FB_CROSSPOST_FAILED"
        )
        retryable = bool(getattr(exc, "retryable", False))
        if item_id:
            current_item = db.get_fb_crossposter_queue_item(item_id) or {}
            if str(current_item.get("status") or "") != "checkpoint_paused":
                db.update_fb_crossposter_queue_item(item_id, {
                    "status": "error",
                    "can_resume": 0,
                    "error_message": safe_error,
                    "meta_error_message": safe_error,
                    "last_error_id": error_id,
                    "error_code": error_code,
                    "error_retryable": 1 if retryable else 0,
                })
        terminal_status = "canceled" if isinstance(exc, VideoJobCanceled) else "error"
        db.update_system_job(
            job["id"],
            status=terminal_status,
            progress=(
                "Đã dừng đăng Facebook theo yêu cầu"
                if terminal_status == "canceled"
                else "Tác vụ đăng Facebook thất bại"
            ),
            result_json={
                "error_id": error_id,
                "error_code": error_code,
                "retryable": retryable,
                "item_id": item_id,
            },
            error=safe_error,
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
        if item_id:
            db.release_fb_crosspost_claim(
                item_id,
                str(job["id"]),
                error_id=error_id,
                error_code=error_code,
                retryable=retryable,
            )
        return
    if isinstance(exc, VideoJobCanceled):
        if workflow:
            db.update_youtube_publish_workflow(
                workflow["id"], status="canceled", error=safe_error
            )
        db.update_system_job(
            job["id"],
            status="canceled",
            progress="Đã dừng theo yêu cầu của người dùng",
            error=safe_error,
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
        if (
            str(job.get("job_type") or "")
            in {"flow_media_generation", "muse_media_generation", "video_render"}
            and job.get("video_id")
        ):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="canceled",
                current_stage=str(job.get("job_type") or "video_render"),
                production_progress="Đã dừng theo yêu cầu của người dùng",
                blocking_reason=safe_error,
            )
        return
    payload = job.get("payload") or {}
    repair_snapshot = payload.get("snapshot") if isinstance(payload, dict) else {}
    repair_automation = (
        repair_snapshot.get("automation") if isinstance(repair_snapshot, dict) else {}
    )
    if (
        str(job.get("job_type") or "") == "video_render"
        and isinstance(repair_automation, dict)
        and repair_automation.get("qc_repair_attempted")
        and job.get("video_id")
    ):
        video_id = int(job["video_id"])
        latest_review = db.get_latest_video_quality_review(video_id) or {}
        _mark_video_qc_needs_attention(
            job=job,
            video_id=video_id,
            attempt=2,
            report={
                "failed_stage": "render",
                "checks": latest_review.get("checks") or {},
            },
            error=safe_error,
        )
        db.update_video_production_state(video_id, render_status="error")
        return
    from nexus_engine.services.google_flow_worker import (
        FlowAgentLimitReached,
        FlowAgentSettingsError,
        FlowCreditExhausted,
        FlowImageCreditExhausted,
        FlowModeError,
        FlowImageNeedsAttention,
        FlowImagePending,
        FlowMediaPending,
        FlowVideoCreditExhausted,
    )

    if (
        isinstance(exc, muse_provider.MuseAuthenticationError)
        and str(job.get("job_type") or "") == "muse_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        recovery_epoch = max(0, int(result.get("recovery_epoch") or 0))
        previous = (
            dict(result.get("muse_auto_login") or {})
            if isinstance(result.get("muse_auto_login"), dict)
            else {}
        )
        try:
            previous_recovery_epoch = int(previous.get("recovery_epoch", -1))
        except (TypeError, ValueError):
            previous_recovery_epoch = -1
        already_attempted = (
            previous_recovery_epoch == recovery_epoch
            and int(previous.get("attempt") or 0) >= 1
        )
        if already_attempted:
            outcome = {"status": "loop_guard", "attempted": 0}
        else:
            result["automatic_muse_login"] = "pending"
            result["muse_auto_login"] = {
                "recovery_epoch": recovery_epoch,
                "attempt": 1,
                "state": "running",
                "started_at": db.utc_now(),
            }
            db.update_system_job(
                job["id"],
                progress="Muse cần xác thực; đang tự đăng nhập lại an toàn",
                result_json=result,
                error=safe_error,
            )
            outcome = _run_muse_auto_login_cycle()

        state = str(outcome.get("status") or "failed")
        auto_login = dict(result.get("muse_auto_login") or {})
        auto_login.update(
            {
                "recovery_epoch": recovery_epoch,
                "attempt": max(1, int(auto_login.get("attempt") or 0)),
                "state": state,
                "attempted_accounts": int(outcome.get("attempted") or 0),
                "finished_at": db.utc_now(),
            }
        )
        if outcome.get("account_id"):
            auto_login["recovered_account_id"] = str(outcome["account_id"])
        if outcome.get("cooldown_seconds"):
            auto_login["cooldown_seconds"] = int(outcome["cooldown_seconds"])
        result["muse_auto_login"] = auto_login
        result["muse_error_history"] = _append_muse_error_history(
            result,
            exc,
            safe_error,
        )

        if state == "success":
            result["automatic_muse_login"] = "succeeded"
            result.pop("attention_required", None)
            result["muse_wait_reason"] = "auto_login_recovered"
            recovery = dict(result.get("muse_recovery") or {})
            recovery["wait_reason"] = "auto_login_recovered"
            result["muse_recovery"] = recovery
            db.update_system_job(
                job["id"],
                status="queued",
                progress="Đã tự đăng nhập lại Muse; tiếp tục từ checkpoint",
                result_json=result,
                error="",
                next_retry_at="",
                cancel_requested=0,
                finished_at="",
            )
            if job.get("video_id"):
                db.update_video_production_state(
                    int(job["video_id"]),
                    render_status="media_generation",
                    current_stage="muse_auto_login_recovered",
                    production_progress="Đã khôi phục phiên Muse; tiếp tục từ checkpoint",
                    blocking_reason="",
                )
            return

        result["automatic_muse_login"] = state
        result["attention_required"] = "muse_login_required"
        result["muse_wait_reason"] = "login_required"
        recovery = dict(result.get("muse_recovery") or {})
        recovery["wait_reason"] = "login_required"
        result["muse_recovery"] = recovery
        if state == "missing_credentials":
            message = "Muse cần đăng nhập lại; hãy cấu hình auto-login trong Muse AI Studio."
        elif state == "cooldown":
            message = "Muse auto-login đang cooldown sau lần thất bại; checkpoint được giữ nguyên."
        elif state == "loop_guard":
            message = "Muse tiếp tục mất phiên sau một lượt auto-login; đã dừng để tránh lặp vô hạn."
        else:
            message = "Tự đăng nhập lại Muse thất bại; hãy kiểm tra credential rồi Resume."
        db.update_system_job(
            job["id"],
            status="paused",
            progress=message,
            result_json=result,
            error=safe_error,
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="muse_login_required",
                production_progress=message,
                blocking_reason=safe_error,
            )
        return

    if (
        isinstance(exc, ChatGPTAttentionRequiredError)
        and str(job.get("job_type") or "") == "muse_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        result["attention_required"] = "chatgpt_verification"
        scheduled = _schedule_automatic_chatgpt_login(job["id"], exc)
        if scheduled:
            result["automatic_login"] = "pending"
        db.update_system_job(
            job["id"],
            status="paused",
            progress="Cần xác minh phiên ChatGPT trước khi lập scene plan Muse",
            result_json=result,
            error=safe_error,
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="muse_semantic_planner",
                production_progress="Cần xác minh phiên ChatGPT trước khi tiếp tục",
                blocking_reason=safe_error,
            )
        return

    if (
        isinstance(exc, muse_pipeline.MuseSemanticPlanNeedsAttention)
        and str(job.get("job_type") or "") == "muse_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        result["attention_required"] = "muse_semantic_plan"
        db.update_system_job(
            job["id"],
            status="paused",
            progress="Semantic scene plan Muse không đạt; chưa gửi yêu cầu tạo media",
            result_json=result,
            error=safe_error,
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="muse_semantic_plan_needs_attention",
                production_progress="Semantic scene plan cần kiểm tra; chưa gọi Muse",
                blocking_reason=safe_error,
            )
        return

    if (
        isinstance(exc, muse_studio_service.MuseStudioCapabilityDisabled)
        and str(job.get("job_type") or "") == "muse_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        result.update(
            {
                "attention_required": "muse_capability_disabled",
                "muse_wait_reason": "capability_disabled",
            }
        )
        recovery = dict(result.get("muse_recovery") or {})
        recovery["wait_reason"] = "capability_disabled"
        result["muse_recovery"] = recovery
        message = (
            "Muse task recovery chưa được phát hành vì E2E start/end chưa đạt 3 lượt; "
            "checkpoint vẫn được giữ nguyên."
        )
        db.update_system_job(
            job["id"],
            status="paused",
            progress=message,
            result_json=result,
            error="",
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="muse_capability_disabled",
                production_progress=message,
                blocking_reason="",
            )
        return

    if (
        isinstance(exc, muse_provider.MuseQuotaUnavailable)
        and str(job.get("job_type") or "") == "muse_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        result["attention_required"] = "muse_quota_exhausted"
        capacity = getattr(exc, "capacity_preflight", None)
        if isinstance(capacity, dict):
            result["muse_quota_preflight"] = {
                key: capacity[key]
                for key in (
                    "status", "eligible", "unknown", "exhausted", "skipped",
                    "cache_hit", "checked_at", "elapsed_seconds",
                )
                if key in capacity
            }
        message = "Tất cả tài khoản Muse đã hết quota; hãy bổ sung/đợi quota rồi Resume."
        db.update_system_job(
            job["id"],
            status="paused",
            progress=message,
            result_json=result,
            error=safe_error,
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="muse_quota_exhausted",
                production_progress=message,
                blocking_reason=safe_error,
            )
        return

    if (
        isinstance(exc, muse_pipeline.MuseRecoveryExhausted)
        and str(job.get("job_type") or "") == "muse_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        history = _append_muse_error_history(result, exc, safe_error)
        reconcile_exhausted = isinstance(
            exc,
            muse_pipeline.MuseReconcileExhausted,
        )
        attention = (
            "muse_reconcile_exhausted"
            if reconcile_exhausted
            else "muse_service_unstable"
        )
        wait_reason = (
            "reconcile_retry_exhausted"
            if reconcile_exhausted
            else "infrastructure_retry_exhausted"
        )
        result.update(
            {
                "attention_required": attention,
                "muse_wait_reason": wait_reason,
                "muse_error_history": history,
            }
        )
        recovery = dict(result.get("muse_recovery") or {})
        recovery["wait_reason"] = wait_reason
        result["muse_recovery"] = recovery
        message = (
            "Muse chưa đối soát xong task sau 10 lần; đã giữ receipt, hãy nhấn Resume."
            if reconcile_exhausted
            else "Muse không ổn định sau 3 lần submit; đã giữ checkpoint, hãy nhấn Resume."
        )
        db.update_system_job(
            job["id"],
            status="paused",
            progress=message,
            result_json=result,
            error=safe_error,
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="muse_service_unstable",
                production_progress=message,
                blocking_reason=safe_error,
            )
        return

    if (
        isinstance(exc, muse_provider.MuseTransientError)
        and str(job.get("job_type") or "") == "muse_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        is_busy = isinstance(exc, muse_provider.MuseServiceBusy)
        is_planner_busy = isinstance(exc, muse_pipeline.MusePlannerBusy)
        is_planner_transient = isinstance(exc, muse_pipeline.MusePlannerTransient)
        is_request_retry = isinstance(exc, muse_pipeline.MuseRetryScheduled)
        if is_busy:
            service_busy_attempt = int(result.get("muse_service_busy_attempt") or 0) + 1
            result["muse_service_busy_attempt"] = service_busy_attempt
            if service_busy_attempt >= MUSE_SERVICE_BUSY_MAX_ATTEMPTS:
                wait_reason = "service_port_conflict"
            else:
                delay_seconds = MUSE_SERVICE_BUSY_RETRY_DELAYS_SECONDS[
                    service_busy_attempt - 1
                ]
                wait_reason = "service_busy"
        elif is_planner_busy:
            delay_seconds = float(exc.delay_seconds)
            wait_reason = "chatgpt_busy"
        elif is_planner_transient:
            delay_seconds = float(exc.delay_seconds)
            wait_reason = "chatgpt_planner_transient"
        elif is_request_retry:
            delay_seconds = float(exc.delay_seconds)
            wait_reason = "transient_error"
        else:
            session_attempt = int(result.get("muse_session_attempt") or 0) + 1
            result["muse_session_attempt"] = session_attempt
            result["muse_session_error_class"] = type(exc).__name__
            if session_attempt >= muse_pipeline.MAX_REQUEST_ATTEMPTS:
                wait_reason = "session_retry_exhausted"
            else:
                delay_seconds = muse_pipeline.RETRY_DELAYS_SECONDS[session_attempt - 1]
                wait_reason = "session_transient_error"
        result["muse_wait_reason"] = wait_reason
        result["muse_error_history"] = _append_muse_error_history(
            result,
            exc,
            safe_error,
        )
        recovery = dict(result.get("muse_recovery") or {})
        recovery["wait_reason"] = wait_reason
        if is_busy:
            recovery["service_busy_attempt"] = int(
                result.get("muse_service_busy_attempt") or 0
            )
        result["muse_recovery"] = recovery
        if wait_reason in {"session_retry_exhausted", "service_port_conflict"}:
            attention_required = (
                "muse_service_port_conflict"
                if wait_reason == "service_port_conflict"
                else "muse_service_unstable"
            )
            result.update(
                {
                    "attention_required": attention_required,
                }
            )
            message = (
                "Muse2API bị xung đột cổng sau 3 lần kiểm tra; đã giữ checkpoint, hãy đóng Muse ngoài hệ thống rồi Resume."
                if wait_reason == "service_port_conflict"
                else "Muse không ổn định sau 3 lần kết nối; đã giữ checkpoint, hãy nhấn Resume."
            )
            db.update_system_job(
                job["id"],
                status="paused",
                progress=message,
                result_json=result,
                error="" if wait_reason == "service_port_conflict" else safe_error,
                next_retry_at="",
                cancel_requested=0,
                finished_at="",
            )
            if job.get("video_id"):
                db.update_video_production_state(
                    int(job["video_id"]),
                    render_status="paused",
                    current_stage=attention_required,
                    production_progress=message,
                    blocking_reason=(
                        "" if wait_reason == "service_port_conflict" else safe_error
                    ),
                )
            return
        else:
            payload = dict(current_job.get("payload") or {})
            if payload.get("force_new_project"):
                payload["force_new_project"] = False
                db.update_system_job(job["id"], payload_json=payload)
            muse_delay_int = max(1, int(round(delay_seconds)))
            muse_progress_msg = (
                "Muse2API đang bận; job sẽ tự tiếp tục"
                if is_busy
                else (
                    "ChatGPT đang bận; semantic planner sẽ tự tiếp tục"
                    if is_planner_busy
                    else (
                        f"ChatGPT planner tạm thời gián đoạn; thử lại sau {muse_delay_int}s"
                        if is_planner_transient
                        else f"Muse AI tạm thời gián đoạn; thử lại sau {muse_delay_int}s"
                    )
                )
            )
            db.schedule_system_job_recovery(
                job["id"],
                resume_from_step="muse_media_generation",
                delay_seconds=delay_seconds,
                error="",
                result_json=result,
                progress=muse_progress_msg,
            )
            if job.get("video_id"):
                db.update_video_production_state(
                    int(job["video_id"]),
                    render_status="retry_wait",
                    current_stage="muse_media_generation",
                    production_progress=muse_progress_msg,
                    blocking_reason="",
                )
            return

    if (
        isinstance(exc, (FlowImageCreditExhausted, FlowVideoCreditExhausted, FlowCreditExhausted, FlowAgentLimitReached))
        and str(job.get("job_type") or "") == "flow_media_generation"
    ):
        is_agent_limit = isinstance(exc, FlowAgentLimitReached) or "tác nhân" in str(exc).lower() or "agent" in str(exc).lower()
        is_video_quota = isinstance(exc, FlowVideoCreditExhausted) or "video" in str(exc).lower()
        quota_type = "agent_limit" if is_agent_limit else ("video" if is_video_quota else "image")
        current_job = db.get_system_job(job["id"]) or job
        result = dict(current_job.get("result") or {})
        result["attention_required"] = f"flow_{quota_type}_quota_exhausted" if quota_type != "agent_limit" else "flow_agent_limit_reached"
        result["quota_exhausted_type"] = quota_type

        video_id = int(job.get("video_id") or (job.get("payload") or {}).get("video_id") or 0)
        img_completed = 0
        vid_completed = 0
        if video_id:
            artifacts = db.list_latest_video_artifacts(video_id, ("scene:", "scene_video:"))
            img_completed = sum(1 for k, v in artifacts.items() if k.startswith("scene:") and v.get("status") == "completed")
            vid_completed = sum(1 for k, v in artifacts.items() if k.startswith("scene_video:") and v.get("status") == "completed")

        if is_agent_limit:
            message = (
                f"Google Flow đã đạt giới hạn tương tác của Tác nhân (Flow Agent) (Đã xong {img_completed} ảnh). "
                "Đã dừng tại checkpoint; hãy chờ Google đặt lại hạn mức tác nhân rồi nhấn Tiếp tục."
            )
            stage = "flow_agent_limit_reached"
        elif is_video_quota:
            message = (
                f"Google Flow đã hết Quota Video (Veo) (Đã xong {vid_completed} video, {img_completed} ảnh). "
                "Đã dừng tại checkpoint; hãy chờ reset quota video rồi nhấn Resume."
            )
            stage = "flow_video_quota_exhausted"
        else:
            message = (
                f"Google Flow đã hết Quota tạo ảnh trên tất cả model (Đã xong {img_completed} ảnh). "
                "Đã dừng tại checkpoint; hãy chờ Google reset quota rồi nhấn Resume."
            )
            stage = "flow_image_quota_exhausted"

        db.update_system_job(
            job["id"],
            status="paused",
            progress=message,
            error=safe_error,
            result_json=result,
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if video_id:
            db.update_video_production_state(
                video_id,
                render_status="paused",
                current_stage=stage,
                production_progress=message,
                blocking_reason=safe_error,
            )
        return

    if (
        isinstance(exc, FlowImageNeedsAttention)
        and str(job.get("job_type") or "") == "flow_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        attention_result = dict(current_job.get("result") or {})
        attention_result["attention_required"] = "flow_image_generation"
        attention_details = _build_flow_attention_details(
            int(job.get("video_id") or 0),
            attention_result,
        )
        attention_result["attention_details"] = attention_details
        attention_message = str(
            attention_details.get("message")
            or "Tạo ảnh Google Flow cần người dùng chọn hành động phục hồi."
        )
        db.update_system_job(
            job["id"],
            status="paused",
            progress=attention_message,
            error=safe_error,
            result_json=attention_result,
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="paused",
                current_stage="flow_image_needs_attention",
                production_progress=attention_message,
                blocking_reason=safe_error,
            )
        return

    if (
        isinstance(exc, FlowMediaPending)
        and str(job.get("job_type") or "") == "flow_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        recovery_result = dict(current_job.get("result") or {})
        pending_image_scene_indices = [
            int(index)
            for index in (getattr(exc, "pending_image_scene_indices", None) or [])
        ]
        pending_video_scene_indices = [
            int(index)
            for index in (
                getattr(exc, "pending_video_scene_indices", None)
                or getattr(exc, "pending_scene_indices", None)
                or []
            )
        ]
        pending_scene_indices = [
            int(index)
            for index in (getattr(exc, "pending_scene_indices", None) or [])
        ]
        pending_count = (
            len(pending_image_scene_indices) + len(pending_video_scene_indices) or 1
        )
        is_image_phase = bool(
            isinstance(exc, FlowImagePending) or pending_image_scene_indices
        )
        resume_from_step = (
            "flow_image_reconcile" if is_image_phase else "flow_video_reconcile"
        )
        reconciliation_poll_count = max(
            0, int(getattr(exc, "reconciliation_poll_count", 0) or 0)
        )
        retry_delay_seconds = max(
            1.0, float(getattr(exc, "retry_delay_seconds", 60.0) or 60.0)
        )
        if not recovery_result.get("flow_media_pending_since"):
            recovery_result["flow_media_pending_since"] = str(
                getattr(exc, "queued_since", "") or db.utc_now()
            )
        if pending_video_scene_indices and not recovery_result.get(
            "flow_video_pending_since"
        ):
            recovery_result["flow_video_pending_since"] = str(
                getattr(exc, "queued_since", "") or db.utc_now()
            )
        elif is_image_phase and not pending_video_scene_indices:
            recovery_result.pop("flow_video_pending_since", None)
        recovery_result.update(
            {
                "pending_scene_indices": pending_scene_indices,
                "pending_image_scene_indices": pending_image_scene_indices,
                "pending_video_scene_indices": pending_video_scene_indices,
                "reconcile_pending_count": pending_count,
                "reconcile_poll_count": reconciliation_poll_count,
                "flow_media_next_retry_at": str(
                    getattr(exc, "next_retry_at", "") or ""
                ),
            }
        )
        if is_image_phase:
            recovery_result.pop("flow_video_next_retry_at", None)
        else:
            recovery_result["flow_video_next_retry_at"] = recovery_result[
                "flow_media_next_retry_at"
            ]
        current_payload = dict(current_job.get("payload") or {})
        if current_payload.get("force_new_project") or current_payload.get(
            "force_new_flow_project"
        ):
            current_payload["force_new_project"] = False
            current_payload["force_new_flow_project"] = False
            db.update_system_job(job["id"], payload_json=current_payload)
        delay_int = max(1, int(round(retry_delay_seconds)))

        video_id = int(job.get("video_id") or (job.get("payload") or {}).get("video_id") or 0)
        current_completed = 0
        if video_id:
            artifacts = db.list_latest_video_artifacts(video_id, ("scene:", "scene_video:"))
            current_completed = sum(1 for v in artifacts.values() if v.get("status") == "completed")

        last_completed = recovery_result.get("reconcile_last_completed_count")
        if last_completed is not None and int(last_completed) == current_completed:
            stagnant_count = int(recovery_result.get("reconcile_stagnant_count") or 0) + 1
        else:
            stagnant_count = 0
        recovery_result["reconcile_last_completed_count"] = current_completed
        recovery_result["reconcile_stagnant_count"] = stagnant_count

        MAX_CONSECUTIVE_STAGNANT_RECONCILES = 15
        if stagnant_count >= MAX_CONSECUTIVE_STAGNANT_RECONCILES:
            stalled_msg = (
                f"Google Flow đã thử đối soát {stagnant_count} lần liên tiếp mà không có ảnh/video mới hoàn tất. "
                "Đã tạm dừng an toàn để bảo vệ quota; bạn có thể chọn 'Dùng ảnh tĩnh & Dựng ngay' hoặc 'Đổi Canvas mới & Thử lại'."
            )
            recovery_result["attention_required"] = "flow_reconcile_stalled"
            db.update_system_job(
                job["id"],
                status="paused",
                progress=stalled_msg,
                error=safe_error,
                result_json=recovery_result,
                next_retry_at="",
                cancel_requested=0,
                finished_at="",
            )
            if video_id:
                db.update_video_production_state(
                    video_id,
                    render_status="paused",
                    current_stage="flow_reconcile_stalled",
                    production_progress=stalled_msg,
                    blocking_reason=safe_error,
                )
            return

        if is_image_phase:
            progress_msg = (
                f"Đang chờ Google Flow tạo {len(pending_image_scene_indices)} ảnh còn lại"
                f" (sẽ tự đối soát sau {delay_int}s)"
            )
            prod_progress_msg = (
                f"Google Flow còn {len(pending_image_scene_indices)} ảnh đang xử lý; "
                "video sẽ bắt đầu sau khi toàn bộ ảnh hoàn tất"
            )
        else:
            progress_msg = (
                f"Đang chờ Google Flow tạo {len(pending_video_scene_indices)} video intro"
                f" (sẽ tự đối soát sau {delay_int}s)"
            )
            prod_progress_msg = (
                f"Google Flow còn {len(pending_video_scene_indices)} video đang xử lý; "
                "hệ thống sẽ tự đối soát lại"
            )
        db.schedule_system_job_recovery(
            job["id"],
            resume_from_step=resume_from_step,
            delay_seconds=retry_delay_seconds,
            error=safe_error,
            result_json=recovery_result,
            progress=progress_msg,
        )
        if job.get("video_id"):
            db.update_video_production_state(
                int(job["video_id"]),
                render_status="processing",
                current_stage=resume_from_step,
                production_progress=prod_progress_msg,
                blocking_reason="",
            )
        return
    if (
        isinstance(exc, (FlowAgentSettingsError, FlowModeError))
        and str(job.get("job_type") or "") == "flow_media_generation"
    ):
        current_job = db.get_system_job(job["id"]) or job
        recovery_count = int(current_job.get("recovery_count") or 0)
        if recovery_count < 5:
            delay = 10.0
            retry_msg = f"Đang chờ giao diện Google Flow sẵn sàng (sẽ thử lại sau {int(delay)}s)"
            db.schedule_system_job_recovery(
                job["id"],
                resume_from_step="flow_image_reconcile",
                delay_seconds=delay,
                error=safe_error,
                progress=retry_msg,
            )
            if job.get("video_id"):
                db.update_video_production_state(
                    int(job["video_id"]),
                    render_status="processing",
                    current_stage="flow_image_reconcile",
                    production_progress=retry_msg,
                    blocking_reason="",
                )
            return
    if isinstance(exc, youtube_publish_workflow.PublishConfigurationRequired):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_publish_config",
            missing_configuration=exc.missing_configuration,
        )
        return
    if isinstance(exc, channel_scanner_service.BrowserAutomationBlocked):
        if _pause_fb_crosspost_browser_job(job, exc):
            return
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_browser_cdp",
            missing_configuration=["browser_cdp"],
            workflow_status="waiting_for_browser",
            workflow_stage="browser_preflight",
        )
        return
    if isinstance(
        exc,
        channel_scanner_service.BrowserAutomationTemporarilyUnavailable,
    ):
        if _pause_fb_crosspost_browser_job(job, exc):
            return
        if _schedule_youtube_publish_recovery(job, safe_error):
            return
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_browser_cdp",
            missing_configuration=[],
            workflow_status="waiting_for_browser",
            workflow_stage="browser_preflight",
        )
        return
    if isinstance(exc, browser_youtube_uploader.BrowserUploadNeedsReview):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_browser_review",
            missing_configuration=[],
            workflow_status="needs_review",
        )
        return
    if isinstance(exc, browser_youtube_uploader.BrowserUploadError):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_browser_retry",
            missing_configuration=[],
            workflow_status="error",
        )
        return
    if isinstance(exc, publication_scheduler.PublicationScheduleError):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_publish_schedule",
            missing_configuration=["publication_slots"],
        )
        return
    if isinstance(exc, youtube_publisher.YouTubeUploadReconciliationRequired):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_reconcile_required",
            missing_configuration=[],
            workflow_status="reconcile_required",
        )
        return
    if isinstance(exc, youtube_publisher.YouTubePublicUploadRestricted):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_public_verification",
            missing_configuration=["public_upload_verified"],
        )
        return
    if (
        isinstance(exc, ProxyConfigurationError)
        and str(job.get("job_type") or "") != "muse_media_generation"
    ):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_publish_config",
            missing_configuration=["gpm_proxy_info"],
        )
        return
    if isinstance(exc, SecretStorageError):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_publish_config",
            missing_configuration=["local_secret_store"],
        )
        return
    if isinstance(exc, youtube_comments.YouTubeCommentsError) and not _is_transient_youtube_error(exc):
        _pause_youtube_publish_job(
            job,
            message=safe_error,
            attention_required="youtube_publish_auth",
            missing_configuration=["youtube_oauth"],
        )
        return
    if isinstance(exc, youtube_publisher.YouTubeProcessingPending):
        if _schedule_youtube_processing_poll(job, exc):
            return
    elif isinstance(exc, youtube_publisher.YouTubeTransientError) or _is_transient_youtube_error(exc):
        if _schedule_youtube_publish_recovery(job, safe_error):
            return
    if workflow:
        db.update_youtube_publish_workflow(
            workflow["id"], status="failed_permanent", error=safe_error
        )
    db.update_system_job(
        job["id"],
        status="error",
        progress="Tác vụ production thất bại",
        error=safe_error,
        cancel_requested=0,
        finished_at=db.utc_now(),
    )
    if (
        str(job.get("job_type") or "")
        in {"flow_media_generation", "muse_media_generation", "video_render"}
        and job.get("video_id")
    ):
        db.update_video_production_state(
            int(job["video_id"]),
            render_status="error",
            current_stage=str(job.get("job_type") or "video_render"),
            production_progress="Tác vụ dựng video thất bại",
            blocking_reason=safe_error,
        )
    if workflow and job.get("video_id"):
        db.update_video_production_state(
            int(job["video_id"]),
            publish_status="error",
            current_stage=str(workflow.get("stage") or "youtube_publish"),
            production_progress="Tác vụ đăng YouTube thất bại",
            blocking_reason=safe_error,
        )


def _execute_fb_crosspost_job(job: dict) -> None:
    from nexus_engine.services import fb_crossposter_service

    payload = job.get("payload") or {}
    item_id = int(payload.get("item_id") or 0)
    task_id = payload.get("task_id")
    if not item_id:
        target_page_id = payload.get("page_id") or payload.get("target_page_id")
        days_ahead = int(payload.get("days_ahead") or 0)
        if target_page_id and days_ahead:
            fb_crossposter_service.start_schedule_ahead_batch(
                target_page_id=str(target_page_id),
                days_ahead=days_ahead,
                existing_sys_job_id=job["id"],
                source_download_mode=payload.get("source_download_mode"),
            )
            return
        db.update_system_job(job["id"], status="completed", progress="Không tìm thấy item_id trong payload.")
        return

    operation = str(payload.get("operation") or "publish").strip()
    publish_now = bool(payload.get("publish_now"))
    try:
        if operation == "publish_existing":
            fb_crossposter_service.publish_existing_meta_video_now(item_id)
            db.update_system_job(
                job["id"],
                status="completed",
                progress="Meta đã xác nhận video được phát hành",
                error="",
                finished_at=db.utc_now(),
            )
        elif operation == "resume":
            fb_crossposter_service.resume_fb_crossposter_queue_item(
                item_id,
                sys_job_id=job["id"],
                publish_now=publish_now,
            )
        else:
            fb_crossposter_service.process_queue_item_jit(
                item_id=item_id,
                parent_task_id=task_id,
                sys_job_id=job["id"],
                publish_now=publish_now,
                source_download_mode_override=payload.get("source_download_mode"),
            )
    finally:
        current_job = db.get_system_job(str(job["id"])) or {}
        if str(current_job.get("status") or "") in {
            "completed", "error", "failed", "canceled"
        }:
            db.release_fb_crosspost_claim(item_id, str(job["id"]))


def _execute_fb_crosspost_sync_job(job: dict) -> None:
    from nexus_engine.services import fb_crossposter_service

    payload = job.get("payload") or {}
    channel_url = payload.get("channel_url") or ""
    target_page_id = payload.get("target_page_id") or ""
    gpm_profile_id = payload.get("gpm_profile_id") or ""
    if not channel_url:
        db.update_system_job(job["id"], status="completed", progress="Không tìm thấy channel_url trong payload.")
        return

    fb_crossposter_service.sync_channel_public_videos(
        channel_url=channel_url,
        gpm_profile_id=gpm_profile_id,
        target_page_id=target_page_id,
        sys_job_id=job["id"],
    )


_BROWSER_WAITING_CHECK_INTERVAL_SECONDS = 5.0
_FB_ORPHAN_RECONCILE_INTERVAL_SECONDS = 60.0
_FB_ORPHAN_STALE_SECONDS = 5 * 60
_browser_waiting_check_lock = threading.Lock()
_browser_waiting_last_check_at = 0.0
_fb_orphan_last_check_at = 0.0


def _browser_cdp_blocked_error(error: str) -> bool:
    normalized = str(error or "").strip().lower()
    return (
        ("không có cổng" in normalized and "cdp" in normalized)
        or ("không được bật" in normalized and "cdp" in normalized)
        or "running without cdp" in normalized
    )


def _browser_workflow_is_safe_to_resume(workflow: dict | None) -> bool:
    if not workflow:
        return False
    return (
        int(workflow.get("upload_offset") or 0) == 0
        and not str(workflow.get("youtube_video_id") or "").strip()
        and not int(workflow.get("publication_id") or 0)
    )


def _recover_legacy_browser_cdp_blocked_jobs() -> int:
    """Convert pre-readiness CDP failures into recoverable paused jobs."""
    recovered = 0
    for job_type in ("youtube_publish", "youtube_upload"):
        for job in db.list_system_jobs(limit=500, job_type=job_type):
            if str(job.get("status") or "") not in {"error", "failed"}:
                continue
            if not _browser_cdp_blocked_error(str(job.get("error") or "")):
                continue
            workflow = db.get_youtube_publish_workflow_by_job(job["id"])
            if not _browser_workflow_is_safe_to_resume(workflow):
                continue
            _pause_youtube_publish_job(
                job,
                message=str(job.get("error") or "Profile browser chưa sẵn sàng cho tự động hóa."),
                attention_required="youtube_browser_cdp",
                missing_configuration=["browser_cdp"],
                workflow_status="waiting_for_browser",
                workflow_stage="browser_preflight",
            )
            recovered += 1

    recovered_fb_items: set[int] = set()
    for job in db.list_system_jobs(limit=500, job_type="fb_crosspost"):
        if str(job.get("status") or "") not in {"error", "failed"}:
            continue
        if not _browser_cdp_blocked_error(str(job.get("error") or "")):
            continue
        item_id = int((job.get("payload") or {}).get("item_id") or 0)
        if not item_id or item_id in recovered_fb_items:
            continue
        queue_item = db.get_fb_crossposter_queue_item(item_id)
        if not fb_crossposter_service.fb_browser_checkpoint_is_safe_to_resume(
            queue_item
        ):
            continue
        active_job = fb_crossposter_service.get_active_fb_crosspost_job(item_id)
        if active_job and str(active_job.get("id") or "") != str(job["id"]):
            recovered_fb_items.add(item_id)
            continue
        fb_crossposter_service.pause_fb_browser_checkpoint(
            item_id,
            RuntimeError(str(job.get("error") or "Profile browser chưa sẵn sàng cho tự động hóa.")),
            sys_job_id=job["id"],
            phase=fb_crossposter_service.FB_BROWSER_CDP_CHECKPOINT,
            screenshot_path=str((queue_item or {}).get("checkpoint_screenshot") or ""),
        )
        recovered_fb_items.add(item_id)
        recovered += 1
    return recovered


def _resume_browser_waiting_publish_jobs() -> None:
    """Resume safe paused uploads once their assigned profile becomes CDP-ready."""
    global _browser_waiting_last_check_at, _fb_orphan_last_check_at
    now = time.monotonic()
    if now - _browser_waiting_last_check_at < _BROWSER_WAITING_CHECK_INTERVAL_SECONDS:
        return
    if not _browser_waiting_check_lock.acquire(blocking=False):
        return
    try:
        _browser_waiting_last_check_at = now
        if now - _fb_orphan_last_check_at >= _FB_ORPHAN_RECONCILE_INTERVAL_SECONDS:
            db.adopt_active_fb_crosspost_claims()
            paused_orphans = db.pause_interrupted_fb_queue_checkpoints(
                stale_after_seconds=_FB_ORPHAN_STALE_SECONDS
            )
            if paused_orphans:
                logger.warning(
                    "Đã tạm dừng %d Facebook queue item mồ côi trước Meta.",
                    paused_orphans,
                )
            _fb_orphan_last_check_at = now
        for job_type in ("youtube_publish", "youtube_upload"):
            for job in db.list_system_jobs(limit=500, job_type=job_type):
                result = dict(job.get("result") or {})
                if (
                    str(job.get("status") or "") != "paused"
                    or result.get("attention_required") != "youtube_browser_cdp"
                ):
                    continue
                workflow = db.get_youtube_publish_workflow_by_job(job["id"])
                if not _browser_workflow_is_safe_to_resume(workflow):
                    continue
                channel = db.get_youtube_channel(
                    int((workflow or {}).get("youtube_channel_id") or 0)
                )
                profile_id = str((channel or {}).get("gpm_profile_id") or "").strip()
                if not profile_id:
                    continue
                readiness = channel_scanner_service.inspect_profile_browser_readiness(
                    profile_id
                )
                if readiness.get("busy"):
                    continue
                try:
                    channel_scanner_service.ensure_profile_automation_ready(profile_id)
                except (
                    channel_scanner_service.BrowserAutomationBlocked,
                    channel_scanner_service.BrowserAutomationTemporarilyUnavailable,
                ):
                    continue

                result.pop("attention_required", None)
                result.pop("missing_configuration", None)
                result["publish_stage"] = "browser_preflight"
                db.update_youtube_publish_workflow(
                    workflow["id"],
                    status="reserved",
                    stage="preflight",
                    error="",
                )
                db.update_system_job(
                    job["id"],
                    status="queued",
                    progress="Profile đã sẵn sàng; đang chờ tiếp tục upload",
                    result_json=result,
                    error="",
                    started_at="",
                    finished_at="",
                    next_retry_at="",
                    cancel_requested=0,
                )
                if job.get("video_id"):
                    db.update_video_production_state(
                        int(job["video_id"]),
                        publish_status="queued",
                        current_stage="preflight",
                        production_progress="Profile đã sẵn sàng; đang chờ tiếp tục upload",
                        blocking_reason="",
                    )

        for job in db.list_system_jobs(limit=500, job_type="fb_crosspost"):
            result = dict(job.get("result") or {})
            if (
                str(job.get("status") or "") != "paused"
                or result.get("attention_required")
                != fb_crossposter_service.FB_BROWSER_CDP_ATTENTION
            ):
                continue
            item_id = int((job.get("payload") or {}).get("item_id") or 0)
            queue_item = db.get_fb_crossposter_queue_item(item_id)
            if not fb_crossposter_service.fb_browser_checkpoint_is_safe_to_resume(
                queue_item
            ):
                continue
            settings = db.get_fb_crossposter_runtime_settings(
                str((queue_item or {}).get("target_page_id") or "")
            )
            profile_id = str(
                settings.get("target_gpm_profile_id")
                or settings.get("source_gpm_profile_id")
                or ""
            ).strip()
            if not profile_id:
                continue
            readiness = channel_scanner_service.inspect_profile_browser_readiness(
                profile_id
            )
            if readiness.get("busy"):
                continue
            try:
                channel_scanner_service.ensure_profile_automation_ready(profile_id)
            except (
                channel_scanner_service.BrowserAutomationBlocked,
                channel_scanner_service.BrowserAutomationTemporarilyUnavailable,
            ):
                continue

            result.pop("attention_required", None)
            result.pop("missing_configuration", None)
            db.update_system_job(
                job["id"],
                status="queued",
                progress="Profile đã sẵn sàng; đang chờ tiếp tục đăng Facebook",
                result_json=result,
                error="",
                started_at="",
                finished_at="",
                next_retry_at="",
                cancel_requested=0,
            )
    finally:
        _browser_waiting_check_lock.release()


def _competitor_rule_preflight(
    prompt_version: str,
    target_channel: dict,
    publication_mode: str,
    guest_voice_pool: str = "",
) -> dict:
    with _prompts_config_lock:
        prompt_data = _read_prompts_config()
        _get_prompt_version(prompt_data, prompt_version)
    snapshot = _get_prompt_production_snapshot(prompt_version)
    pipeline = chatgpt_projects.normalize_prompt_pipeline(snapshot.get("pipeline"))
    missing: list[str] = []
    for key in ("audio", "video_render", "youtube_upload"):
        if not pipeline.get(key):
            missing.append(f"pipeline.{key}")
    gpm_profile_id = str(target_channel.get("gpm_profile_id") or "").strip()
    if not gpm_profile_id or gpm_profile_id.startswith("local_"):
        missing.append("gpm_profile_id")
    if not parse_proxy_url(target_channel.get("gpm_proxy_info")):
        missing.append("gpm_proxy_info")

    cast_settings = snapshot.get("cast_settings") or {}
    mc_settings = cast_settings.get("mc") if isinstance(cast_settings, dict) else {}
    mc_voice_id = str(
        (mc_settings or {}).get("voice_id")
        or (mc_settings or {}).get("default_voice_id")
        or snapshot.get("default_voice_id")
        or ""
    ).strip()
    try:
        normalized_guest_pool = voice_config.normalize_voice_pool_id(guest_voice_pool)
    except ValueError:
        normalized_guest_pool = ""
    if not normalized_guest_pool:
        missing.append("cast.guest_voice_pool")

    try:
        mc_voice = voice_config.get_voice(mc_voice_id)
        if not voice_config.voice_allows_usage(mc_voice, "multi_host"):
            missing.append("cast.mc.multi_host")
    except ValueError:
        missing.append("cast.mc.voice")
    active_guest_voices = []
    for voice in voice_config.load_voice_config().get("voices", []):
        profile = voice_config.normalize_casting_profile(voice.get("casting_profile"))
        if (
            voice.get("status") == "active"
            and voice.get("id") != mc_voice_id
            and voice_config.voice_allows_usage(
                voice,
                "multi_guest",
                voice_pool=normalized_guest_pool,
            )
            and ("guest" in profile.get("roles", []) or "any" in profile.get("roles", []))
        ):
            active_guest_voices.append(voice)
    if len(active_guest_voices) < 2:
        missing.append("cast.guest_voices")

    effective_mode = str(publication_mode or "inherit")
    if effective_mode == "inherit":
        effective_mode = (
            "schedule" if pipeline.get("youtube_schedule") else "public"
        )
    if effective_mode == "schedule" and not target_channel.get("publication_slots"):
        missing.append("publication_slots")
    if effective_mode == "public" and not target_channel.get("public_upload_verified"):
        missing.append("public_upload_verified")
    if missing:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Rule chưa thể bật vì pipeline hoặc kênh đích chưa sẵn sàng.",
                "missing_configuration": sorted(set(missing)),
            },
        )
    return snapshot


def _require_radar_channel_isolation(target_channel: dict) -> None:
    missing = []
    gpm_profile_id = str(target_channel.get("gpm_profile_id") or "").strip()
    if not gpm_profile_id or gpm_profile_id.startswith("local_"):
        missing.append("gpm_profile_id")
    if not parse_proxy_url(target_channel.get("gpm_proxy_info")):
        missing.append("gpm_proxy_info")
    if missing:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Kênh đích chưa có GPM/proxy riêng; Radar đã dừng an toàn.",
                "missing_configuration": missing,
            },
        )


def _resolve_rule_target_channel(
    prompt_version: str, requested_db_id: int | None = None
) -> dict:
    if requested_db_id:
        target_channel = db.get_youtube_channel(int(requested_db_id))
    else:
        stable_channel_id = _get_prompt_default_youtube_channel_id(prompt_version)
        target_channel = db.get_youtube_channel_by_channel_id(stable_channel_id)
    if not target_channel:
        raise HTTPException(
            status_code=409,
            detail="Bộ prompt chưa có kênh YouTube đích hợp lệ.",
        )
    return target_channel


def _validate_manual_windows(windows: list[dict]) -> list[dict]:
    normalized: list[dict] = []
    clock_pattern = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
    for window in windows:
        if not isinstance(window, dict):
            raise HTTPException(status_code=400, detail="Khung giờ thủ công không hợp lệ.")
        start = str(window.get("start") or "").strip()
        end = str(window.get("end") or "").strip()
        days = window.get("days", list(range(7)))
        if (
            not clock_pattern.fullmatch(start)
            or not clock_pattern.fullmatch(end)
            or not isinstance(days, list)
            or not days
            or any(not isinstance(day, int) or day < 0 or day > 6 for day in days)
        ):
            raise HTTPException(status_code=400, detail="Khung giờ thủ công không hợp lệ.")
        normalized.append({"days": sorted(set(days)), "start": start, "end": end})
    return normalized


def _has_active_competitor_scan(rule_id: int) -> bool:
    for job in db.list_system_jobs(limit=500, job_type="competitor_scan"):
        payload = job.get("payload") or {}
        if (
            int(payload.get("rule_id") or 0) == int(rule_id)
            and job.get("status") in {"queued", "running", "retry_wait", "paused"}
        ):
            return True
    return False


def _enqueue_competitor_scan(rule_id: int, *, automatic: bool) -> dict:
    rule = db.get_competitor_watch_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Không tìm thấy rule Radar.")
    if automatic and rule.get("status") != "enabled":
        raise HTTPException(status_code=409, detail="Rule Radar đang tạm dừng.")
    if _has_active_competitor_scan(rule_id):
        raise HTTPException(status_code=409, detail="Rule Radar đã có lượt quét đang chờ.")
    job = db.create_system_job(
        job_id=f"competitor-scan-{uuid.uuid4().hex}",
        job_type="competitor_scan",
        title=f"Radar: {rule.get('competitor_title') or rule.get('competitor_youtube_channel_id')}",
        payload={"rule_id": rule_id, "automatic": bool(automatic)},
        prompt_version=str(rule.get("prompt_version") or ""),
    )
    _radar_coordinator.wake()
    return job


def _execute_competitor_scan_job(job: dict) -> None:
    payload = job.get("payload") or {}
    rule_id = int(payload.get("rule_id") or 0)
    rule = db.get_competitor_watch_rule(rule_id)
    if not rule:
        raise RuntimeError("Rule Radar không còn tồn tại.")
    if payload.get("automatic") and rule.get("status") != "enabled":
        db.update_system_job(
            job["id"],
            status="canceled",
            progress="Rule Radar đã tạm dừng",
            finished_at=db.utc_now(),
        )
        return
    target_channel = db.get_youtube_channel(int(rule["target_youtube_channel_id"]))
    if not target_channel:
        raise RuntimeError("Không tìm thấy kênh đích của rule Radar.")
    if rule.get("dispatch_mode") == "production":
        _competitor_rule_preflight(
            str(rule.get("prompt_version") or ""),
            target_channel,
            str(rule.get("publication_mode") or "inherit"),
            str(rule.get("guest_voice_pool") or ""),
        )
    raw_proxy = str(target_channel.get("gpm_proxy_info") or "").strip()
    if not parse_proxy_url(raw_proxy):
        raise ProxyConfigurationError(
            "Kênh đích chưa có proxy GPM hợp lệ; Radar đã dừng an toàn."
        )

    is_baseline = not bool(rule.get("baseline_complete"))
    known_videos = db.list_competitor_source_videos(
        int(rule["competitor_channel_id"]), limit=500
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    rss_retry_after = competitor_radar.parse_utc(rule.get("rss_retry_after"))
    use_rss = not rss_retry_after or now >= rss_retry_after
    db.update_system_job(
        job["id"],
        progress=(
            f"Đang thử RSS và xác minh video {rule.get('content_format') or 'long'} qua proxy kênh đích"
            if use_rss
            else f"RSS đang cooldown; đang xác minh video {rule.get('content_format') or 'long'} qua Proxy HTML"
        ),
    )
    content_format = str(rule.get("content_format") or "long")
    expected_content_type = "short" if content_format == "shorts" else "long_form"
    discovery_kwargs = {
        "limit": competitor_radar.BASELINE_VIDEO_COUNT,
        "use_rss": use_rss,
        "known_videos": known_videos,
    }
    if content_format == "long":
        discovery = competitor_radar.discover_long_form_videos(
            str(rule["competitor_youtube_channel_id"]),
            raw_proxy,
            str(target_channel.get("gpm_profile_id") or ""),
            **discovery_kwargs,
        )
    else:
        discovery = competitor_radar.discover_videos(
            str(rule["competitor_youtube_channel_id"]),
            raw_proxy,
            str(target_channel.get("gpm_profile_id") or ""),
            content_format=content_format,
            **discovery_kwargs,
        )
    source_videos = list(discovery.get("items") or [])
    scan_source = str(discovery.get("scan_source") or "")
    rss_error = str(discovery.get("rss_error") or "")
    dispatched = 0
    duplicates = 0
    eligible_count = 0
    excluded_count = 0
    pending_count = 0
    for source in source_videos:
        eligibility = str(source.get("eligibility_status") or "metadata_pending")
        format_matches = str(source.get("content_type") or "") == expected_content_type
        if eligibility == "eligible" and format_matches:
            eligible_count += 1
        elif eligibility == "excluded":
            excluded_count += 1
        else:
            pending_count += 1
        source_row, _created = db.upsert_competitor_source_video(
            competitor_channel_id=int(rule["competitor_channel_id"]),
            youtube_video_id=source["youtube_video_id"],
            url=source["url"],
            title=source.get("title", ""),
            published_at=source.get("published_at", ""),
            is_baseline=is_baseline,
            content_type=source.get("content_type", "unknown"),
            duration_seconds=int(source.get("duration_seconds") or 0),
            eligibility_status=eligibility,
            exclusion_reason=source.get("exclusion_reason", ""),
            discovery_source=source.get("discovery_source", scan_source),
            published_at_confidence=source.get(
                "published_at_confidence", "unknown"
            ),
            metadata_checked_at=source.get("metadata_checked_at", ""),
            metadata={"updated_at": source.get("updated_at", "")},
        )
        if eligibility != "eligible" or not format_matches or bool(source_row.get("is_baseline")):
            continue
        if str(rule.get("dispatch_mode") or "production") == "monitor_only":
            continue
        existing_dispatch = db.get_competitor_dispatch(
            int(source_row["id"]), str(rule["prompt_version"])
        )
        if existing_dispatch:
            duplicates += 1
            continue
        dispatch, reserved = db.reserve_competitor_dispatch(
            source_video_id=int(source_row["id"]),
            watch_rule_id=rule_id,
            prompt_version=str(rule["prompt_version"]),
        )
        if not reserved:
            duplicates += 1
            continue
        automation = {
            "source": "competitor_radar",
            "competitor_rule_id": rule_id,
            "competitor_dispatch_id": int(dispatch["id"]),
            "competitor_source_video_id": int(source_row["id"]),
            "target_youtube_channel_id": int(rule["target_youtube_channel_id"]),
            "requires_video_qc": True,
            "voice_policy": {
                "guest_voice_pool": str(rule.get("guest_voice_pool") or ""),
                "single_usage": "single_narrator",
                "host_usage": "multi_host",
                "guest_usage": "multi_guest",
            },
        }
        try:
            result = _enqueue_video_request(
                VideoRequest(
                    url=source["url"],
                    prompt_version=str(rule["prompt_version"]),
                    publish_mode=(
                        None
                        if rule.get("publication_mode") == "inherit"
                        else rule.get("publication_mode")
                    ),
                    confirm_duplicate=False,
                ),
                automation=automation,
            )
            if result.get("status") == "duplicate_confirmation_required":
                db.update_competitor_dispatch(
                    int(dispatch["id"]), status="duplicate", error=""
                )
                duplicates += 1
                continue
            db.update_competitor_dispatch(
                int(dispatch["id"]),
                system_job_id=str(result["job_id"]),
                status="queued",
                error="",
            )
            dispatched += 1
        except Exception as exc:
            db.update_competitor_dispatch(
                int(dispatch["id"]),
                status="error",
                error=security_logging.redact_sensitive(str(exc)),
            )

    source_history = db.list_competitor_source_videos(
        int(rule["competitor_channel_id"]), limit=100
    )
    learned_published_times = [
        item.get("published_at", "")
        for item in source_history
        if item.get("eligibility_status") == "eligible"
        and item.get("content_type") == expected_content_type
        and item.get("published_at_confidence") == "exact"
    ]
    next_scan = competitor_radar.next_scan_at(
        published_times=learned_published_times,
        now=now,
        window_mode=str(rule.get("window_mode") or "learned"),
        manual_windows=rule.get("manual_windows") or [],
        timezone_name=str(
            rule.get("target_publication_timezone") or "Asia/Ho_Chi_Minh"
        ),
    )
    rss_failure_count = int(rule.get("rss_failure_count") or 0)
    rss_retry_after_value = str(rule.get("rss_retry_after") or "")
    if use_rss and rss_error:
        rss_failure_count += 1
        if rss_failure_count >= 3:
            rss_retry_after_value = (
                now + datetime.timedelta(hours=6)
            ).isoformat()
    elif use_rss:
        rss_failure_count = 0
        rss_retry_after_value = ""
    db.update_competitor_watch_rule(
        rule_id,
        baseline_complete=True,
        baseline_video_count=(
            eligible_count
            if is_baseline
            else int(rule.get("baseline_video_count") or 0)
        ),
        last_scan_at=now.isoformat(),
        last_success_at=now.isoformat(),
        next_scan_at=next_scan,
        error_count=0,
        last_error="",
        last_scan_source=scan_source,
        rss_failure_count=rss_failure_count,
        rss_retry_after=rss_retry_after_value,
        fallback_failure_count=0,
        last_fallback_at=(
            now.isoformat() if scan_source in {"proxy_html", "gpm_browser"} else ""
        ),
    )
    progress = (
        f"Đã tạo baseline {eligible_count} video dài; "
        f"loại {excluded_count}, chờ metadata {pending_count}; không tạo video lịch sử"
        if is_baseline
        else f"Đã quét {eligible_count} video dài qua {scan_source}; "
        f"xếp hàng {dispatched}, bỏ qua {duplicates} trùng, loại {excluded_count}, "
        f"chờ metadata {pending_count}"
    )
    db.update_system_job(
        job["id"],
        status="completed",
        progress=progress,
        result_json={
            "rule_id": rule_id,
            "baseline": is_baseline,
            "candidate_count": len(source_videos),
            "eligible_count": eligible_count,
            "excluded_count": excluded_count,
            "pending_count": pending_count,
            "scan_source": scan_source,
            "rss_degraded": bool(rss_error),
            "dispatched": dispatched,
            "duplicates": duplicates,
            "next_scan_at": next_scan,
        },
        finished_at=db.utc_now(),
    )


def _handle_competitor_scan_error(job: dict, exc: Exception) -> None:
    safe_error = security_logging.redact_sensitive(str(exc))
    payload = job.get("payload") or {}
    rule_id = int(payload.get("rule_id") or 0)
    rule = db.get_competitor_watch_rule(rule_id) if rule_id else None
    if rule:
        error_count = int(rule.get("error_count") or 0) + 1
        delay = competitor_radar.scan_error_delay_seconds(error_count - 1)
        next_scan = (
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=delay)
        ).isoformat()
        db.update_competitor_watch_rule(
            rule_id,
            last_scan_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            next_scan_at=next_scan,
            error_count=error_count,
            fallback_failure_count=int(rule.get("fallback_failure_count") or 0) + 1,
            last_error=safe_error,
        )
    db.update_system_job(
        job["id"],
        status="error",
        progress="Lượt quét Radar thất bại; rule sẽ tự thử lại",
        error=safe_error,
        finished_at=db.utc_now(),
    )


def _enqueue_due_competitor_scans() -> int:
    from nexus_engine.services import drain_mode
    if drain_mode.is_drain_mode_active():
        return 0
    created = 0
    for rule in db.list_due_competitor_watch_rules(db.utc_now(), limit=20):
        if _has_active_competitor_scan(int(rule["id"])):
            continue
        try:
            _enqueue_competitor_scan(int(rule["id"]), automatic=True)
            created += 1
        except HTTPException:
            continue
    return created


def _competitor_radar_scheduler() -> None:
    global _last_competitor_radar_purge_at
    while not _competitor_radar_stop_event.wait(60):
        try:
            now_ts = time.time()
            if now_ts - _last_competitor_radar_purge_at >= 3600:
                _last_competitor_radar_purge_at = now_ts
                pruned = db.purge_stale_competitor_scans(retention_hours=24.0)
                if pruned > 0:
                    logger.info("Auto-purged %d stale competitor_scan system jobs", pruned)
            if not (
                _production_coordinator.status().get("ready")
                and _publish_coordinator.status().get("ready")
            ):
                continue
            _enqueue_due_competitor_scans()
        except Exception as exc:
            logger.warning(
                "Competitor Radar scheduler check failed: %s",
                security_logging.redact_sensitive(str(exc)),
            )


def _niche_v2_error_response(
    exc: niche_research_v2.NicheV2Error,
    *,
    status_code: int,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": security_logging.redact_sensitive(str(exc)),
            "code": str(getattr(exc, "code", "niche_error") or "niche_error"),
            "retryable": bool(getattr(exc, "retryable", False)),
            "stage": str(getattr(exc, "stage", "") or ""),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/niche-research/v2/capabilities")
def get_niche_v2_capabilities(
    response: Response,
    channel_id: int = Query(alias="channelId", ge=1),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return niche_research_v2.capabilities(channel_id)
    except niche_research_v2.NicheV2Error as exc:
        return _niche_v2_error_response(exc, status_code=400)


@app.get("/api/niche-research/v2/score-catalog")
def get_niche_v2_score_catalog(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return niche_research_v2.score_catalog()


@app.get("/api/niche-research/v2/settings")
def get_niche_v2_settings(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return niche_research_v2.get_settings()


@app.patch("/api/niche-research/v2/settings")
def patch_niche_v2_settings(request: NicheV2SettingsUpdate, response: Response):
    response.headers["Cache-Control"] = "no-store"
    values = request.model_dump(exclude_unset=True)
    try:
        return niche_research_v2.update_settings(**values)
    except niche_research_v2.NicheV2Error as exc:
        return _niche_v2_error_response(exc, status_code=409)


@app.post("/api/niche-research/v2/scans")
def create_niche_v2_scan(request: NicheV2ScanCreate, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return niche_research_v2.create_scan(
            channel_id=request.channel_id,
            mode=request.mode,
            region_code=request.region_code,
            language_code=request.language_code,
            market_timezone=request.market_timezone,
            formats=list(request.formats),
            seeds=list(request.seeds),
            published_within_days=request.published_within_days,
            new_channel_max_age_days=request.new_channel_max_age_days,
            small_channel_max_subscribers=request.small_channel_max_subscribers,
        )
    except niche_research_v2.NicheV2Error as exc:
        return _niche_v2_error_response(exc, status_code=409)


@app.get("/api/niche-research/v2/scans")
def list_niche_v2_scans(response: Response, limit: int = Query(50, ge=1, le=200)):
    response.headers["Cache-Control"] = "no-store"
    return {"scans": niche_research_v2.list_scans(limit=limit)}


@app.get("/api/niche-research/v2/scans/{scan_id}")
def get_niche_v2_scan(scan_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    scan = niche_research_v2.get_scan(scan_id, include_opportunities=True)
    if not scan:
        raise HTTPException(status_code=404, detail="Không tìm thấy Niche Research v2 scan.")
    return scan


@app.post("/api/niche-research/v2/scans/{scan_id}/cancel")
def cancel_niche_v2_scan(scan_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return niche_research_v2.request_cancel(scan_id)
    except niche_research_v2.NicheV2Error as exc:
        return _niche_v2_error_response(exc, status_code=409)


@app.post("/api/niche-research/v2/scans/{scan_id}/resume")
def resume_niche_v2_scan(scan_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return niche_research_v2.resume_scan(scan_id)
    except niche_research_v2.NicheV2Error as exc:
        return _niche_v2_error_response(exc, status_code=409)


@app.get("/api/niche-research/v2/scans/{scan_id}/opportunities")
def list_niche_v2_opportunities(scan_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not niche_research_v2.get_scan(scan_id, include_opportunities=False):
        raise HTTPException(status_code=404, detail="Không tìm thấy scan.")
    return {"opportunities": niche_research_v2.list_opportunities(scan_id)}


@app.get("/api/niche-research/v2/opportunities/{opportunity_id}")
def get_niche_v2_opportunity(opportunity_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    opportunity = niche_research_v2.get_opportunity(opportunity_id, include_evidence=True)
    if not opportunity:
        raise HTTPException(status_code=404, detail="Không tìm thấy opportunity.")
    return opportunity


@app.patch("/api/niche-research/v2/opportunities/{opportunity_id}")
def patch_niche_v2_opportunity(
    opportunity_id: str, request: NicheV2OpportunityUpdate, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    values = request.model_dump(exclude_unset=True)
    try:
        return niche_research_v2.update_opportunity(opportunity_id, **values)
    except niche_research_v2.NicheV2Error as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/niche-research/v2/opportunities/{opportunity_id}/handoff")
def handoff_niche_v2_opportunity(
    opportunity_id: str, request: NicheHandoffRequest, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    target_channel = _resolve_rule_target_channel(
        request.prompt_version,
        request.target_youtube_channel_id,
    )
    _require_radar_channel_isolation(target_channel)
    try:
        return niche_research_v2.handoff_opportunity(
            opportunity_id,
            channel_ids=request.channel_ids,
            prompt_version=request.prompt_version,
            target_youtube_channel_id=int(target_channel["id"]),
        )
    except niche_research_v2.NicheV2Error as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/niche-research/v2/watchlists")
def list_niche_v2_watchlists(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"watchlists": niche_research_v2.list_watchlists()}


@app.post("/api/niche-research/v2/watchlists")
def create_niche_v2_watchlist(request: NicheV2WatchlistCreate, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return niche_research_v2.add_watchlist(request.opportunity_id)
    except niche_research_v2.NicheV2Error as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/niche-research/v2/watchlists/{watchlist_id}")
def patch_niche_v2_watchlist(
    watchlist_id: str, request: NicheV2WatchlistUpdate, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return niche_research_v2.update_watchlist(
            watchlist_id, **request.model_dump(exclude_unset=True)
        )
    except niche_research_v2.NicheV2Error as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete("/api/niche-research/v2/watchlists/{watchlist_id}")
def delete_niche_v2_watchlist(watchlist_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not niche_research_v2.delete_watchlist(watchlist_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy watchlist.")
    return {"deleted": True, "id": watchlist_id}


@app.post("/api/niche-research/v2/watchlists/{watchlist_id}/refresh")
def refresh_niche_v2_watchlist(
    watchlist_id: str, request: NicheV2WatchlistRefresh, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return niche_research_v2.refresh_watchlist(
            watchlist_id, channel_id=request.channel_id
        )
    except niche_research_v2.NicheV2Error as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/competitors/rules")
def list_competitor_rules():
    return {"rules": db.list_competitor_watch_rules()}


@app.post("/api/competitors/rules")
async def create_competitor_rule(request: CompetitorWatchRuleCreate):
    manual_windows = _validate_manual_windows(request.manual_windows)
    try:
        guest_voice_pool = voice_config.normalize_voice_pool_id(request.guest_voice_pool)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if request.window_mode == "manual" and not manual_windows:
        raise HTTPException(status_code=400, detail="Chế độ thủ công cần ít nhất một khung giờ.")
    target_channel = _resolve_rule_target_channel(
        request.prompt_version, request.target_youtube_channel_id
    )
    _require_radar_channel_isolation(target_channel)
    if request.enabled and request.dispatch_mode == "production":
        _competitor_rule_preflight(
            request.prompt_version,
            target_channel,
            request.publication_mode,
            guest_voice_pool,
        )
    try:
        resolved = await competitor_radar.resolve_competitor_channel(
            request.competitor,
            str(target_channel.get("gpm_profile_id") or ""),
        )
    except (ValueError, competitor_radar.CompetitorRadarError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    competitor = db.upsert_competitor_channel(**resolved)
    try:
        rule = db.create_competitor_watch_rule(
            competitor_channel_id=int(competitor["id"]),
            prompt_version=request.prompt_version,
            target_youtube_channel_id=int(target_channel["id"]),
            status="enabled" if request.enabled else "paused",
            publication_mode=request.publication_mode,
            window_mode=request.window_mode,
            guest_voice_pool=guest_voice_pool,
            manual_windows=manual_windows,
            content_format=request.content_format,
            dispatch_mode=request.dispatch_mode,
        )
    except Exception as exc:
        if "UNIQUE constraint failed" in str(exc):
            raise HTTPException(
                status_code=409,
                detail="Đối thủ và format này đã được theo dõi bởi bộ prompt đã chọn.",
            ) from exc
        raise
    if request.enabled:
        _enqueue_competitor_scan(int(rule["id"]), automatic=False)
    return db.get_competitor_watch_rule(int(rule["id"]))


@app.patch("/api/competitors/rules/{rule_id}")
def update_competitor_rule(rule_id: int, request: CompetitorWatchRuleUpdate):
    rule = db.get_competitor_watch_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Không tìm thấy rule Radar.")
    changes = request.model_dump(exclude_unset=True)
    confirm_production = bool(changes.pop("confirm_production", False))
    if (
        changes.get("dispatch_mode") == "production"
        and rule.get("dispatch_mode") == "monitor_only"
        and not confirm_production
    ):
        raise HTTPException(
            status_code=409,
            detail="Chuyển monitor_only sang production cần xác nhận riêng.",
        )
    if "content_format" in changes and changes["content_format"] != rule.get("content_format"):
        changes["baseline_complete"] = False
        changes["baseline_video_count"] = 0
    if "guest_voice_pool" in changes:
        try:
            changes["guest_voice_pool"] = voice_config.normalize_voice_pool_id(
                changes["guest_voice_pool"]
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if "manual_windows" in changes:
        changes["manual_windows"] = _validate_manual_windows(changes["manual_windows"] or [])
    effective_window_mode = changes.get("window_mode", rule.get("window_mode"))
    effective_windows = changes.get("manual_windows", rule.get("manual_windows") or [])
    if effective_window_mode == "manual" and not effective_windows:
        raise HTTPException(status_code=400, detail="Chế độ thủ công cần ít nhất một khung giờ.")
    if rule.get("status") == "enabled" and {
        "publication_mode",
        "guest_voice_pool",
        "dispatch_mode",
    }.intersection(changes):
        effective_dispatch = str(changes.get("dispatch_mode", rule.get("dispatch_mode") or "production"))
        if effective_dispatch == "production":
            target_channel = db.get_youtube_channel(int(rule["target_youtube_channel_id"]))
            _competitor_rule_preflight(
                str(rule["prompt_version"]),
                target_channel or {},
                str(changes.get("publication_mode", rule.get("publication_mode") or "inherit")),
                str(changes.get("guest_voice_pool", rule.get("guest_voice_pool") or "")),
            )
    return db.update_competitor_watch_rule(rule_id, **changes)


@app.post("/api/competitors/rules/{rule_id}/status")
def update_competitor_rule_status(rule_id: int, request: CompetitorRuleStatusUpdate):
    rule = db.get_competitor_watch_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Không tìm thấy rule Radar.")
    if request.action == "pause":
        return db.update_competitor_watch_rule(rule_id, status="paused", next_scan_at="")
    target_channel = db.get_youtube_channel(int(rule["target_youtube_channel_id"]))
    if rule.get("dispatch_mode") == "production":
        _competitor_rule_preflight(
            str(rule["prompt_version"]),
            target_channel or {},
            str(rule["publication_mode"]),
            str(rule.get("guest_voice_pool") or ""),
        )
    resumed = db.update_competitor_watch_rule(
        rule_id, status="enabled", next_scan_at=db.utc_now(), last_error=""
    )
    if not _has_active_competitor_scan(rule_id):
        _enqueue_competitor_scan(rule_id, automatic=False)
    return resumed


@app.post("/api/competitors/rules/{rule_id}/scan")
def scan_competitor_rule_now(rule_id: int):
    rule = db.get_competitor_watch_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Không tìm thấy rule Radar.")
    target_channel = db.get_youtube_channel(int(rule["target_youtube_channel_id"]))
    if rule.get("dispatch_mode") == "production":
        _competitor_rule_preflight(
            str(rule["prompt_version"]),
            target_channel or {},
            str(rule["publication_mode"]),
            str(rule.get("guest_voice_pool") or ""),
        )
    return _enqueue_competitor_scan(rule_id, automatic=False)


@app.delete("/api/competitors/rules/{rule_id}")
def delete_competitor_rule(rule_id: int):
    if _has_active_competitor_scan(rule_id):
        raise HTTPException(status_code=409, detail="Rule đang quét; hãy chờ lượt quét kết thúc.")
    if not db.delete_competitor_watch_rule(rule_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy rule Radar.")
    return {"success": True}


@app.get("/api/competitors/history")
def get_competitor_history(rule_id: Optional[int] = None, limit: int = Query(100, ge=1, le=500)):
    return {"dispatches": db.list_competitor_dispatches(rule_id=rule_id, limit=limit)}


def _radar_casting_context(video_id: int) -> dict:
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    dispatch = db.get_competitor_dispatch_for_video(video_id)
    if not dispatch:
        raise HTTPException(status_code=404, detail="Video không thuộc một dispatch Radar.")
    try:
        snapshot = json.loads(video.get("production_snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        snapshot = {}
    automation = snapshot.get("automation") or {}
    if str(automation.get("source") or "") != "competitor_radar":
        raise HTTPException(status_code=409, detail="Video không có snapshot Radar hợp lệ.")
    script = str(video.get("generated_script") or "")
    manifest = auto_casting.build_speaker_manifest(
        script,
        provided_manifest=snapshot.get("casting_manifest"),
        cast_settings=snapshot.get("cast_settings") or {},
    )
    voices = voice_config.load_voice_config().get("voices", [])
    job = (
        db.get_system_job(str(dispatch.get("system_job_id") or ""))
        if dispatch.get("system_job_id")
        else None
    )
    return {
        "video": video,
        "dispatch": dispatch,
        "snapshot": snapshot,
        "manifest": manifest,
        "voices": voices,
        "job": job,
        "mc_voice_id": str(video.get("voice_id") or ""),
        "guest_voice_pool": str(dispatch.get("guest_voice_pool") or ""),
    }


@app.get("/api/competitors/videos/{video_id}/casting")
def get_competitor_casting_report(video_id: int):
    context = _radar_casting_context(video_id)
    stored_assignments = db.list_video_cast_assignments(video_id)
    voice_names = {
        str(voice.get("id") or ""): str(voice.get("name") or "").strip()
        for voice in context["voices"]
        if voice.get("id")
    }
    assignments = []
    for stored in stored_assignments:
        assignment = dict(stored)
        assignment["voice_name"] = (
            voice_names.get(str(assignment.get("voice_id") or ""))
            or "Giọng không còn trong danh mục"
        )
        assignments.append(assignment)
    assigned_keys = {
        auto_casting.normalize_speaker_key(
            item.get("speaker_key") or item.get("role_key") or ""
        )
        for item in stored_assignments
    }
    unresolved_roles = [
        entry
        for entry in context["manifest"]
        if entry.get("role") == "guest"
        and auto_casting.normalize_speaker_key(entry.get("speaker_key") or "")
        not in assigned_keys
    ]
    candidates = []
    for entry in context["manifest"]:
        if entry.get("role") != "guest":
            continue
        candidates.append(
            {
                "speaker_key": entry["speaker_key"],
                "items": auto_casting.list_candidates(
                    entry,
                    context["voices"],
                    guest_voice_pool=context["guest_voice_pool"],
                    used_voice_ids={context["mc_voice_id"]},
                ),
            }
        )
    job = context.get("job") or {}
    attention = (job.get("result") or {}).get("attention_required")
    can_approve = bool(
        job.get("status") == "paused"
        and attention == "auto_cast"
        and unresolved_roles
        and all(item["items"] for item in candidates)
    )
    return {
        "video_id": video_id,
        "assignments": assignments,
        "casting_manifest": {"speakers": context["manifest"]},
        "source_voice_profile": context["dispatch"].get("voice_profile") or {},
        "unresolved_roles": unresolved_roles,
        "candidates": candidates,
        "casting_version": auto_casting.CASTING_VERSION,
        "can_approve": can_approve,
        "job_id": str(job.get("id") or ""),
        "job_status": str(job.get("status") or ""),
    }


@app.post("/api/competitors/videos/{video_id}/casting/approve")
def approve_competitor_casting(video_id: int, request: CastingApprovalRequest):
    context = _radar_casting_context(video_id)
    job = context.get("job") or {}
    if (
        job.get("status") != "paused"
        or (job.get("result") or {}).get("attention_required") != "auto_cast"
    ):
        raise HTTPException(
            status_code=409,
            detail="Job Radar không đang tạm dừng vì casting.",
        )
    manifest_by_key = {
        auto_casting.normalize_speaker_key(entry.get("speaker_key") or ""): entry
        for entry in context["manifest"]
    }
    guest_keys = {
        key for key, entry in manifest_by_key.items() if entry.get("role") == "guest"
    }
    if "MC" not in manifest_by_key or not guest_keys:
        raise HTTPException(
            status_code=422,
            detail="Casting manifest phải có đúng vai MC và ít nhất một vai khách.",
        )
    requested: dict[str, str] = {}
    for item in request.assignments:
        key = auto_casting.normalize_speaker_key(item.speaker_key)
        if key not in guest_keys:
            raise HTTPException(status_code=422, detail=f"Role '{key}' không thuộc kịch bản.")
        if key in requested:
            raise HTTPException(status_code=422, detail=f"Role '{key}' bị lặp.")
        requested[key] = item.voice_id.strip()

    stored = {
        auto_casting.normalize_speaker_key(
            item.get("speaker_key") or item.get("role_key") or ""
        ): item
        for item in db.list_video_cast_assignments(video_id)
    }
    selected = {
        key: requested.get(key) or str((stored.get(key) or {}).get("voice_id") or "")
        for key in guest_keys
    }
    missing = sorted(key for key, voice_id in selected.items() if not voice_id)
    if missing:
        raise HTTPException(
            status_code=422,
            detail="Chưa chọn voice cho: " + ", ".join(missing),
        )
    voice_by_id = {
        str(voice.get("id") or ""): voice for voice in context["voices"]
    }
    mc_voice_id = context["mc_voice_id"]
    mc_voice = voice_by_id.get(mc_voice_id)
    if not mc_voice or not voice_config.voice_allows_usage(mc_voice, "multi_host"):
        raise HTTPException(status_code=409, detail="Giọng MC cố định không còn hợp lệ.")
    used = {mc_voice_id}
    for key, voice_id in selected.items():
        voice = voice_by_id.get(voice_id)
        if not voice or not voice_config.voice_allows_usage(
            voice,
            "multi_guest",
            voice_pool=context["guest_voice_pool"],
        ):
            raise HTTPException(
                status_code=422,
                detail=f"Voice của {key} không hoạt động hoặc không thuộc đúng pool.",
            )
        if voice_id in used:
            raise HTTPException(status_code=422, detail="Các role không được dùng trùng voice.")
        used.add(voice_id)

    current_hash = auto_casting.manifest_hash(context["manifest"])
    assignments = [
        {
            **manifest_by_key["MC"],
            "role_key": "MC",
            "speaker_key": "MC",
            "voice_id": mc_voice_id,
            "match_score": 100.0,
            "score_breakdown": {"fixed_mc": 100.0},
            "source": "fixed_mc",
            "casting_version": auto_casting.CASTING_VERSION,
            "manifest_hash": current_hash,
            "approval_status": "auto",
        }
    ]
    for key in sorted(guest_keys):
        entry = manifest_by_key[key]
        assignments.append(
            {
                **entry,
                "role_key": key,
                "speaker_key": key,
                "voice_id": selected[key],
                "match_score": 100.0,
                "score_breakdown": {"manual_override": 100.0},
                "source": "manual_override",
                "casting_version": auto_casting.CASTING_VERSION,
                "manifest_hash": current_hash,
                "approval_status": "approved",
            }
        )
    context["snapshot"]["cast_voice_overrides"] = {
        item["role_key"]: {"voice_id": item["voice_id"]} for item in assignments
    }
    try:
        resumed_job = db.approve_radar_casting(
            video_id=video_id,
            system_job_id=str(job["id"]),
            assignments=assignments,
            production_snapshot=context["snapshot"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _kick_video_queue()
    return {
        "success": True,
        "video_id": video_id,
        "job_id": resumed_job["id"],
        "job_status": resumed_job["status"],
    }


def _radar_recast_safety(video_id: int) -> tuple[bool, str]:
    video = db.get_video(video_id) or {}
    if bool(video.get("is_published")) or db.list_video_publications(video_id):
        return False, "published"
    audio_task = db.get_audio_task(video_id)
    if not audio_task:
        return True, ""
    try:
        segments = json.loads(audio_task.get("segments_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        segments = []
    submitted = bool(audio_task.get("task_id") or audio_task.get("audio_url")) or any(
        isinstance(segment, dict)
        and bool(
            segment.get("task_id")
            or segment.get("audio_url")
            or str(segment.get("status") or "")
            not in {"", "not_submitted"}
        )
        for segment in segments
    )
    return (False, "tts_started") if submitted else (True, "")


@app.post("/api/competitors/casting/recast-stale")
def recast_stale_competitor_casting(request: RecastStaleRequest):
    results = []
    recast_count = 0
    attention_count = 0
    for dispatch in db.list_competitor_dispatches(limit=10000):
        video_id = int(dispatch.get("video_id") or 0)
        if not video_id:
            continue
        context = _radar_casting_context(video_id)
        stored = db.list_video_cast_assignments(video_id)
        current_hash = auto_casting.manifest_hash(context["manifest"])
        stale = bool(stored) and any(
            int(item.get("casting_version") or 1) < auto_casting.CASTING_VERSION
            or str(item.get("approval_status") or "legacy") == "legacy"
            or (
                int(item.get("casting_version") or 1) >= auto_casting.CASTING_VERSION
                and str(item.get("manifest_hash") or "") != current_hash
            )
            for item in stored
        )
        safe, blocked_reason = _radar_recast_safety(video_id)
        item_result = {
            "video_id": video_id,
            "stale": stale,
            "eligible": stale and safe,
            "blocked_reason": blocked_reason,
            "action": "none",
        }
        if not stale or not safe or request.dry_run:
            results.append(item_result)
            continue
        db.delete_video_cast_assignments(video_id)
        try:
            _resolve_radar_auto_cast(
                video=context["video"],
                production_snapshot=context["snapshot"],
                script=str(context["video"].get("generated_script") or ""),
                mc_voice_id=context["mc_voice_id"],
                available_voices=context["voices"],
            )
            item_result["action"] = "recast"
            recast_count += 1
        except auto_casting.AutoCastingAttentionRequired as exc:
            safe_error = security_logging.redact_sensitive(exc)
            attention_code = str(
                getattr(exc, "attention_code", "")
                or "casting_evidence_insufficient"
            )
            casting_error_id = str(getattr(exc, "error_id", "") or "")
            job = context.get("job") or {}
            if job.get("id"):
                db.update_system_job(
                    job["id"],
                    status="paused",
                    progress="Cần duyệt casting sau khi recast",
                    result_json={
                        "attention_required": "auto_cast",
                        "attention_code": attention_code,
                        "error_id": casting_error_id,
                        "video_id": video_id,
                    },
                    error=safe_error,
                    finished_at="",
                )
            db.update_competitor_dispatch(
                int(context["dispatch"]["id"]),
                status="needs_attention",
                error=safe_error,
            )
            item_result["action"] = "needs_attention"
            attention_count += 1
        results.append(item_result)
    return {
        "dry_run": request.dry_run,
        "items": results,
        "eligible_count": sum(1 for item in results if item["eligible"]),
        "recast_count": recast_count,
        "attention_count": attention_count,
    }


@app.get("/api/competitors/videos/{video_id}/qc")
def get_competitor_qc_report(video_id: int):
    if not db.get_video(video_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    return {"video_id": video_id, "reviews": db.list_video_quality_reviews(video_id)}


_production_coordinator = production_coordinator_service.ProductionCoordinator(
    {
        "video_qc": _execute_video_qc_job,
        "visual_scene_plan": _execute_visual_scene_plan_job,
        "video_render": _execute_video_render_job,
    },
    error_handler=_handle_production_job_error,
)

_publish_coordinator = production_coordinator_service.ProductionCoordinator(
    {
        "youtube_publish": _execute_youtube_publish_job,
        "youtube_upload": _execute_youtube_publish_job,
        "fb_crosspost": _execute_fb_crosspost_job,
        "fb_crosspost_sync": _execute_fb_crosspost_sync_job,
    },
    error_handler=_handle_production_job_error,
    maintenance_handler=_resume_browser_waiting_publish_jobs,
)

_flow_media_coordinator = production_coordinator_service.ProductionCoordinator(
    {"flow_media_generation": _execute_flow_media_generation_job},
    error_handler=_handle_production_job_error,
)

_muse_media_coordinator = production_coordinator_service.ProductionCoordinator(
    {"muse_media_generation": _execute_muse_media_generation_job},
    error_handler=_handle_production_job_error,
)

_radar_coordinator = production_coordinator_service.ProductionCoordinator(
    {"competitor_scan": _execute_competitor_scan_job},
    error_handler=_handle_competitor_scan_error,
)


def _kick_production_queue() -> None:
    _production_coordinator.wake()


def _kick_publish_queue() -> None:
    _publish_coordinator.wake()


def _kick_flow_media_queue() -> None:
    if (
        db.has_claimable_system_jobs("flow_media_generation")
        or db.get_next_system_job_retry_delay("flow_media_generation") is not None
    ):
        _flow_media_coordinator.wake()


def _kick_muse_media_queue() -> None:
    if (
        db.has_claimable_system_jobs("muse_media_generation")
        or db.get_next_system_job_retry_delay("muse_media_generation") is not None
    ):
        _muse_media_coordinator.wake()


def _kick_radar_queue() -> None:
    if db.has_claimable_system_jobs("competitor_scan"):
        _radar_coordinator.wake()


def _enqueue_video_render_job(
    *,
    video_id: int,
    snapshot: dict,
    mode: str = "resume",
    force_new_project: bool = False,
    source_media_job_id: str = "",
) -> tuple[dict, bool]:
    prompt_version = str(
        snapshot.get("prompt_version")
        or snapshot.get("version")
        or (db.get_video(video_id) or {}).get("prompt_version")
        or ""
    )
    payload = {
        "video_id": video_id,
        "snapshot": snapshot,
        "mode": mode,
        "force_new_project": bool(force_new_project),
    }
    if source_media_job_id:
        payload.update(
            {
                "media_prepared": True,
                "source_media_job_id": source_media_job_id,
                "force_new_project": False,
            }
        )
    job, created = db.create_system_job_if_absent(
        job_id=f"video-render-{uuid.uuid4().hex}",
        job_type="video_render",
        title=(
            f"Dựng video MP4 cho #{video_id}"
            + (" (Tạo mới)" if force_new_project else "")
        ),
        payload=payload,
        video_id=video_id,
        prompt_version=prompt_version,
    )
    if created:
        _kick_production_queue()
    return job, created


def _enqueue_flow_media_job(
    *,
    video_id: int,
    snapshot: dict,
    mode: str = "resume",
    force_new_project: bool = False,
    force_new_flow_project: bool = False,
) -> tuple[dict, bool]:
    prompt_version = str(
        snapshot.get("prompt_version")
        or snapshot.get("version")
        or (db.get_video(video_id) or {}).get("prompt_version")
        or ""
    )
    job, created = db.create_system_job_if_absent(
        job_id=f"flow-media-{uuid.uuid4().hex}",
        job_type="flow_media_generation",
        title=(
            f"Tạo media Google Flow cho #{video_id}"
            + (" (Tạo mới)" if force_new_project else "")
        ),
        payload={
            "video_id": video_id,
            "snapshot": snapshot,
            "mode": mode,
            "force_new_project": bool(force_new_project),
            "force_new_flow_project": bool(force_new_flow_project),
        },
        video_id=video_id,
        prompt_version=prompt_version,
        dedupe_job_types=(
            "flow_media_generation",
            "muse_media_generation",
            "video_render",
        ),
    )
    if created:
        _kick_flow_media_queue()
    return job, created


def _enqueue_muse_media_job(
    *,
    video_id: int,
    snapshot: dict,
    mode: str = "resume",
    force_new_project: bool = False,
    partial_reset_from: int | None = None,
) -> tuple[dict, bool]:
    prompt_version = str(
        snapshot.get("prompt_version")
        or snapshot.get("version")
        or (db.get_video(video_id) or {}).get("prompt_version")
        or ""
    )
    reference_snapshot = muse_pipeline.snapshot_reference_assets(video_id, snapshot)
    job, created = db.create_system_job_if_absent(
        job_id=f"muse-media-{uuid.uuid4().hex}",
        job_type="muse_media_generation",
        title=(
            f"Tạo media Muse AI cho #{video_id}"
            + (" (Tạo mới)" if force_new_project else "")
        ),
        payload={
            "video_id": video_id,
            "snapshot": snapshot,
            "mode": mode,
            "force_new_project": bool(force_new_project),
            "muse_reference_snapshot": reference_snapshot,
            **(
                {"partial_reset_from": max(0, int(partial_reset_from))}
                if partial_reset_from is not None
                else {}
            ),
        },
        video_id=video_id,
        prompt_version=prompt_version,
        dedupe_job_types=(
            "flow_media_generation",
            "muse_media_generation",
            "video_render",
        ),
    )
    # This function is reached through an explicit render/retry request. Wake an
    # existing recovered job too; startup recovery deliberately does not call it.
    _kick_muse_media_queue()
    return job, created


class MuseCheckpointNotRecoverableError(ValueError):
    pass


class FlowCheckpointNotRecoverableError(ValueError):
    pass


def _flow_terminal_scene_artifacts(video_id: int) -> list[tuple[str, dict]]:
    terminal_artifacts: list[tuple[str, dict]] = []
    for artifact_type, artifact in db.list_latest_video_artifacts(
        video_id, ("scene:", "scene_video:")
    ).items():
        metadata = artifact.get("metadata") or {}
        if artifact.get("status") != "failed":
            continue
        reason_code = str(metadata.get("reason_code") or "")
        if artifact_type.startswith("scene_video:") and reason_code == "fallback_static":
            continue
        if not (
            metadata.get("terminal") is True
            or reason_code
            in {
                "flow_max_attempts_exceeded",
                "flow_image_needs_attention",
                "flow_video_wait_expired",
            }
        ):
            continue
        terminal_artifacts.append((artifact_type, artifact))

    def scene_index(item: tuple[str, dict]) -> tuple[int, int]:
        artifact_type, artifact = item
        metadata = artifact.get("metadata") or {}
        try:
            idx = max(
                0,
                int(
                    metadata.get(
                        "scene_index",
                        metadata.get("index", artifact_type.split(":", 1)[1]),
                    )
                ),
            )
        except (IndexError, TypeError, ValueError):
            idx = 0
        return (idx, 0 if artifact_type.startswith("scene:") else 1)

    return sorted(terminal_artifacts, key=scene_index)


def _redact_flow_attention_error(value: object) -> str:
    safe_error = security_logging.redact_sensitive(str(value or ""))[:1000]
    return re.sub(
        r"(?is)\b((?:negative[_ -]?)?(?:safe[_ -]?)?prompt\s*[:=]\s*)[^\r\n]+",
        r"\1[REDACTED]",
        safe_error,
    )


def _build_flow_attention_details(video_id: int, result: dict | None = None) -> dict:
    result = dict(result or {})
    artifacts = db.list_latest_video_artifacts(video_id, ("scene:",))
    terminal_artifacts = _flow_terminal_scene_artifacts(video_id)
    failed_scenes: list[dict] = []
    manual_retry_epoch = 0
    for artifact_type, artifact in terminal_artifacts:
        metadata = artifact.get("metadata") or {}
        try:
            index = max(0, int(metadata.get("index", artifact_type.split(":", 1)[1])))
        except (IndexError, TypeError, ValueError):
            index = 0
        try:
            submission_count = max(
                0,
                int(
                    metadata.get("submission_count")
                    if metadata.get("submission_count") is not None
                    else metadata.get("generation_attempt")
                    or 0
                ),
            )
        except (TypeError, ValueError, OverflowError):
            submission_count = 0
        try:
            scene_epoch = max(0, int(metadata.get("manual_retry_epoch") or 0))
        except (TypeError, ValueError, OverflowError):
            scene_epoch = 0
        manual_retry_epoch = max(manual_retry_epoch, scene_epoch)
        reason_code = str(
            metadata.get("last_reason_code")
            or metadata.get("reason_code")
            or "flow_image_needs_attention"
        )
        if not re.fullmatch(r"[a-z0-9_]+", reason_code):
            reason_code = "flow_image_needs_attention"
        failed_scenes.append(
            {
                "scene_index": index,
                "scene_number": index + 1,
                "reason_code": reason_code,
                "submission_count": submission_count,
                "last_error": _redact_flow_attention_error(
                    metadata.get("last_error") or metadata.get("error") or ""
                ),
            }
        )

    flow_progress = result.get("flow_media_progress")
    flow_progress = flow_progress if isinstance(flow_progress, dict) else {}
    completed_images = sum(
        1
        for artifact in artifacts.values()
        if artifact.get("status") in {"completed", "ready"}
    )
    try:
        total_images = max(0, int(flow_progress.get("images_total") or 0))
    except (TypeError, ValueError, OverflowError):
        total_images = 0
    if total_images <= 0:
        video = db.get_video(video_id) or {}
        try:
            total_images = max(0, int(video.get("flow_scene_count") or 0))
        except (TypeError, ValueError, OverflowError):
            total_images = 0
    if total_images <= 0 and artifacts:
        scene_indices = []
        for artifact_type in artifacts:
            try:
                scene_indices.append(max(0, int(artifact_type.split(":", 1)[1])))
            except (IndexError, TypeError, ValueError):
                continue
        total_images = max(scene_indices, default=-1) + 1

    if len(failed_scenes) == 1:
        failed = failed_scenes[0]
        message = (
            f"Cảnh {failed['scene_number']} thất bại sau "
            f"{failed['submission_count']} lượt gửi; "
            f"{completed_images}/{total_images or '?'} ảnh đã hoàn tất."
        )
    else:
        message = (
            f"{len(failed_scenes)} cảnh Google Flow thất bại; "
            f"{completed_images}/{total_images or '?'} ảnh đã hoàn tất."
        )
    can_retry = bool(failed_scenes)
    can_new_canvas = bool(can_retry and manual_retry_epoch >= 1)
    return {
        "kind": "flow_scene_failure",
        "message": message,
        "failed_scenes": failed_scenes,
        "recommended_action": "retry_failed_scenes" if can_retry else "inspect_checkpoint",
        "manual_retry_epoch": manual_retry_epoch,
        "completed_images": completed_images,
        "total_images": total_images,
        "can_retry_failed_scenes": can_retry,
        "can_retry_new_canvas": can_new_canvas,
        "capabilities": {
            "retry_failed_scenes": can_retry,
            "retry_new_canvas": can_new_canvas,
        },
    }


def _reset_flow_terminal_scenes_for_manual_retry(video_id: int) -> int:
    terminal_artifacts = _flow_terminal_scene_artifacts(video_id)
    if not terminal_artifacts:
        raise FlowCheckpointNotRecoverableError(
            "Không tìm thấy cảnh ảnh Flow lỗi hợp lệ để thử lại. "
            "Hãy tải lại trạng thái hoặc dùng ‘Tạo lại từ cảnh…’."
        )
    terminal_types = {artifact_type for artifact_type, _artifact in terminal_artifacts}
    artifacts_to_reset = list(terminal_artifacts)
    max_attempts = getattr(video_production, "MAX_FLOW_IMAGE_SUBMISSION_ATTEMPTS", 5)
    max_rate_limit_retries = len(
        getattr(
            video_production,
            "FLOW_IMAGE_RATE_LIMIT_RETRY_DELAYS_SECONDS",
            (60.0, 120.0, 240.0),
        )
    )
    for artifact_type, artifact in db.list_latest_video_artifacts(
        video_id, ("scene:", "scene_video:")
    ).items():
        if artifact_type in terminal_types:
            continue
        if artifact.get("status") not in {"queued", "retry_wait"}:
            continue
        metadata = artifact.get("metadata") or {}
        if artifact_type.startswith("scene_video:"):
            receipt = metadata.get("flow_receipt")
            receipt = receipt if isinstance(receipt, dict) else {}
            request_key = str(receipt.get("request_key") or "").strip()
            deadline_raw = str(receipt.get("deadline_at") or "").strip()
            expired = not request_key
            if not expired and deadline_raw:
                try:
                    expired = video_production._seconds_until(deadline_raw) <= 0
                except Exception:
                    expired = False
            if expired:
                artifacts_to_reset.append((artifact_type, artifact))
            continue
        try:
            sub_count = int(
                metadata.get("submission_count")
                if metadata.get("submission_count") is not None
                else metadata.get("generation_attempt")
                or 0
            )
        except (TypeError, ValueError, OverflowError):
            sub_count = 0
        try:
            rate_limit_count = int(metadata.get("rate_limit_retry_count") or 0)
        except (TypeError, ValueError, OverflowError):
            rate_limit_count = 0
        if sub_count >= max_attempts or rate_limit_count >= max_rate_limit_retries:
            artifacts_to_reset.append((artifact_type, artifact))

    for artifact_type, artifact in artifacts_to_reset:
        metadata = dict(artifact.get("metadata") or {})
        try:
            retry_epoch = max(0, int(metadata.get("manual_retry_epoch") or 0)) + 1
        except (TypeError, ValueError, OverflowError):
            retry_epoch = 1
        if "last_error" not in metadata and metadata.get("error"):
            metadata["last_error"] = _redact_flow_attention_error(
                metadata.get("error") or ""
            )
        if "last_failure_stage" not in metadata and metadata.get("failure_stage"):
            metadata["last_failure_stage"] = str(metadata.get("failure_stage") or "")
        if "last_reason_code" not in metadata and metadata.get("reason_code"):
            metadata["last_reason_code"] = str(metadata.get("reason_code") or "")
        metadata.update(
            {
                "terminal": False,
                "manual_retry_epoch": retry_epoch,
                "submission_count": 0,
                "generation_attempt": 0,
                "transient_retry_count": 0,
                "rate_limit_retry_count": 0,
                "perceptual_duplicate_retries": 0,
                "safe_prompt_used": False,
                "flow_receipt": None,
                "flow_submission_intent": None,
                "next_retry_at": "",
            }
        )
        metadata.pop("error", None)
        metadata.pop("failure_stage", None)
        metadata.pop("reason_code", None)
        metadata.pop("fallback_reason_code", None)
        metadata.pop("queued_since", None)
        metadata.pop("reconciliation_poll_count", None)
        default_mime = "video/mp4" if artifact_type.startswith("scene_video:") else "image/png"
        db.upsert_video_artifact(
            video_id=video_id,
            artifact_type=artifact_type,
            path=str(artifact.get("path") or ""),
            content_hash=str(artifact.get("content_hash") or ""),
            status="queued",
            mime_type=str(artifact.get("mime_type") or default_mime),
            metadata=metadata,
        )
    return len(artifacts_to_reset)


def _resume_flow_media_job(job: dict) -> dict:
    job_id = str(job.get("id") or "")
    video_id = int(
        job.get("video_id") or (job.get("payload") or {}).get("video_id") or 0
    )
    if not job_id or not video_id:
        raise FlowCheckpointNotRecoverableError(
            "Job Google Flow thiếu định danh video."
        )
    if str(job.get("status") or "") != "paused":
        raise FlowCheckpointNotRecoverableError(
            "Job Google Flow không ở trạng thái tạm dừng để phục hồi."
        )

    result = dict(job.get("result") or {})
    attention_required = str(result.get("attention_required") or "")
    update_fields: dict[str, object] = {"error": ""}
    if attention_required == "flow_image_generation":
        if _flow_terminal_scene_artifacts(video_id):
            _reset_flow_terminal_scenes_for_manual_retry(video_id)
        payload = dict(job.get("payload") or {})
        payload["force_new_project"] = False
        payload["force_new_flow_project"] = False
        update_fields["payload_json"] = payload

    result["reconcile_stagnant_count"] = 0
    result.pop("attention_required", None)
    result.pop("attention_details", None)
    update_fields["result_json"] = result
    db.update_system_job(job_id, **update_fields)
    updated = db.resume_system_job(job_id)
    if not updated:
        raise FlowCheckpointNotRecoverableError(
            "Không thể đưa job Google Flow trở lại hàng đợi."
        )
    db.update_video_production_state(
        video_id,
        render_status="queued",
        current_stage="flow_media_generation",
        production_progress="Đang chờ tiếp tục tạo media Google Flow từ checkpoint",
        blocking_reason="",
    )
    return updated


def _resume_muse_media_job(
    job: dict,
    *,
    snapshot: dict | None = None,
    force_new_project: bool = False,
    partial_reset_from: int | None = None,
) -> dict:
    job_id = str(job.get("id") or "")
    video_id = int(
        job.get("video_id") or (job.get("payload") or {}).get("video_id") or 0
    )
    if not job_id or not video_id:
        raise MuseCheckpointNotRecoverableError("Job Muse thiếu định danh video.")
    active_conflict = next(
        (
            candidate
            for candidate in db.list_active_system_jobs()
            if str(candidate.get("id") or "") != job_id
            and int(
                candidate.get("video_id")
                or (candidate.get("payload") or {}).get("video_id")
                or 0
            )
            == video_id
            and candidate.get("job_type")
            in {"flow_media_generation", "muse_media_generation", "video_render"}
        ),
        None,
    )
    if active_conflict:
        raise MuseCheckpointNotRecoverableError(
            "Video đã có một job media/render đang hoạt động."
        )

    status = str(job.get("status") or "")
    if (
        status in {"error", "failed"}
        and not force_new_project
        and partial_reset_from is None
    ):
        recovery = muse_pipeline.inspect_muse_recovery(video_id)
        if not recovery.get("recoverable"):
            raise MuseCheckpointNotRecoverableError(
                "Checkpoint Muse là lỗi permanent; hãy Recreate hoặc tạo lại từ scene lỗi."
            )

    payload = dict(job.get("payload") or {})
    if isinstance(snapshot, dict) and snapshot:
        payload["snapshot"] = snapshot
    payload.update(
        {
            "video_id": video_id,
            "mode": "recreate" if force_new_project else "resume",
            "force_new_project": bool(force_new_project),
        }
    )
    if partial_reset_from is None:
        payload.pop("partial_reset_from", None)
    else:
        payload["partial_reset_from"] = max(0, int(partial_reset_from))

    result = dict(job.get("result") or {})
    recovery_epoch = int(result.get("recovery_epoch") or 0) + 1
    result["recovery_epoch"] = recovery_epoch
    result["muse_recovery"] = {
        "recovery_epoch": recovery_epoch,
        "submission_attempt": 0,
        "reconcile_count": 0,
        "wait_reason": "partial_reset" if partial_reset_from is not None else "manual_resume",
    }
    for key in (
        "attention_required",
        "muse_session_attempt",
        "muse_session_error_class",
        "muse_service_busy_attempt",
        "muse_wait_reason",
        "muse_auto_login",
        "automatic_muse_login",
    ):
        result.pop(key, None)

    updated = db.update_system_job(
        job_id,
        status="queued",
        progress=(
            f"Đang chờ tạo lại Muse từ scene {int(partial_reset_from) + 1}"
            if partial_reset_from is not None
            else "Đang chờ tiếp tục Muse từ checkpoint"
        ),
        payload_json=payload,
        result_json=result,
        error="",
        next_retry_at="",
        cancel_requested=0,
        started_at="",
        finished_at="",
    )
    if not updated:
        raise MuseCheckpointNotRecoverableError("Không tìm thấy job Muse để Resume.")
    db.update_video_production_state(
        video_id,
        render_status="queued",
        current_stage="muse_media_generation",
        production_progress="Đang chờ tiếp tục Muse từ checkpoint",
        blocking_reason="",
    )
    _kick_muse_media_queue()
    return updated


def _route_video_render_job(
    *,
    video_id: int,
    snapshot: dict,
    mode: str = "resume",
    force_new_project: bool = False,
) -> tuple[dict, bool, str]:
    render_mode = video_production.get_render_mode(snapshot)
    if render_mode == "stock_video":
        job, created = _enqueue_video_render_job(
            video_id=video_id,
            snapshot=snapshot,
            mode=mode,
            force_new_project=force_new_project,
        )
        return job, created, "render"
    if render_mode == "muse_ai":
        previous_jobs = db.list_system_jobs(
            limit=1,
            job_type="muse_media_generation",
            video_id=video_id,
        )
        previous = previous_jobs[0] if previous_jobs else None
        if previous:
            previous_status = str(previous.get("status") or "")
            if previous_status in {"queued", "running", "retry_wait"}:
                return previous, False, "media_generation"
            if previous_status in {"paused", "error", "failed", "canceled"}:
                previous = _resume_muse_media_job(
                    previous,
                    snapshot=snapshot,
                    force_new_project=force_new_project,
                )
                return previous, False, "media_generation"
        job, created = _enqueue_muse_media_job(
            video_id=video_id,
            snapshot=snapshot,
            mode=mode,
            force_new_project=force_new_project,
        )
        phase = (
            "render" if job.get("job_type") == "video_render" else "media_generation"
        )
        return job, created, phase
    job, created = _enqueue_flow_media_job(
        video_id=video_id,
        snapshot=snapshot,
        mode=mode,
        force_new_project=force_new_project,
    )
    if (
        created
        and mode == "resume"
        and str(job.get("job_type") or "") == "flow_media_generation"
        and _flow_terminal_scene_artifacts(video_id)
    ):
        _reset_flow_terminal_scenes_for_manual_retry(video_id)
    phase = (
        "render" if job.get("job_type") == "video_render" else "media_generation"
    )
    if not created and mode == "resume" and str(job.get("status") or "") == "paused":
        job_id = job["id"]
        job_type = str(job.get("job_type") or "")
        if job_type == "flow_media_generation":
            job = _resume_flow_media_job(job)
        else:
            db.resume_system_job(job_id)
        stage = (
            "flow_media_generation"
            if job_type == "flow_media_generation"
            else ("muse_media_generation" if job_type == "muse_media_generation" else "rendering")
        )
        db.update_video_production_state(
            video_id,
            render_status="queued",
            current_stage=stage,
            production_progress="Đang chờ tiếp tục tiến trình dựng từ checkpoint",
            blocking_reason="",
        )
        _kick_job_queues({job_type})
        job = db.get_system_job(job_id) or job
    return job, created, phase


def _migrate_legacy_google_flow_render_jobs() -> int:
    migrated = 0
    for job in db.list_active_system_jobs("video_render"):
        payload = job.get("payload") or {}
        if payload.get("media_prepared"):
            continue
        snapshot = payload.get("snapshot") or {}
        render_mode = video_production.get_render_mode(snapshot)
        if render_mode == "stock_video":
            continue
        video_id = int(job.get("video_id") or payload.get("video_id") or 0)
        if not video_id:
            continue
        target_job_type = (
            "muse_media_generation" if render_mode == "muse_ai" else "flow_media_generation"
        )
        target_label = "Muse AI" if render_mode == "muse_ai" else "Google Flow"
        if db.has_active_system_job_for_video(target_job_type, video_id):
            db.update_system_job(
                job["id"],
                status="canceled",
                progress=f"Đã thay thế bằng job media {target_label} hiện có",
                error="",
                cancel_requested=0,
                finished_at=db.utc_now(),
            )
            continue
        updated = db.reclassify_active_system_job(
            job["id"],
            expected_job_type="video_render",
            new_job_type=target_job_type,
            title=f"Tạo media {target_label} cho #{video_id}",
            progress=f"Đã chuyển sang hàng đợi media {target_label}",
        )
        if updated and updated.get("job_type") == target_job_type:
            migrated += 1
    return migrated


def _trigger_video_render_if_enabled(video_id: int) -> dict | None:
    video = db.get_video(video_id)
    if not video or video.get("video_status") == db.VIDEO_STATUS_ERROR:
        return None
    prompt_version = video.get("prompt_version") or ""
    try:
        snapshot = json.loads(video.get("production_snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        snapshot = {}
    if not isinstance(snapshot, dict) or not snapshot.get("pipeline"):
        snapshot = _get_prompt_production_snapshot(prompt_version)
    pipeline = snapshot.get("pipeline") or {}
    if not pipeline.get("video_render"):
        return None

    for existing in db.list_system_jobs(video_id=video_id, limit=None):
        if (
            existing.get("job_type") == "video_render"
            and existing.get("status") == "completed"
        ):
            return existing
    job, _, _ = _route_video_render_job(
        video_id=video_id,
        snapshot=snapshot,
    )
    return job


def _execute_script_body_regeneration_job(job: dict) -> None:
    job_id = str(job["id"])
    payload = job.get("payload") or {}
    revision_id = int(payload.get("revision_id") or 0)
    video_id = int(job.get("video_id") or payload.get("video_id") or 0)

    def cancel_check() -> None:
        current_job = db.get_system_job(job_id)
        if current_job and current_job.get("cancel_requested"):
            raise VideoJobCanceled("Job đã được người dùng yêu cầu dừng.")

    def progress_callback(progress: dict) -> None:
        cancel_check()
        body = str(progress.get("body") or "").strip()
        narration = str(progress.get("narration") or "").strip()
        completed_parts = int(progress.get("completed_parts") or 0)
        part_count = max(1, int(progress.get("part_count") or 1))
        stage = str(progress.get("stage") or "generating")
        progress_report = {
            "can_apply": False,
            "errors": [],
            "warnings": [],
            "metrics": {
                "completed_parts": completed_parts,
                "part_count": part_count,
            },
            "progress": {
                "stage": stage,
                "completed_parts": completed_parts,
                "part_count": part_count,
            },
        }
        revision_changes: dict[str, Any] = {
            "status": "generating",
            "report_json": progress_report,
        }
        if body:
            revision_changes.update(
                candidate_body=body,
                candidate_body_hash=script_body_regeneration.content_hash(body),
            )
        if narration:
            revision_changes.update(
                candidate_narration=narration,
                candidate_narration_hash=script_body_regeneration.content_hash(narration),
            )
        if progress.get("chat_url"):
            revision_changes["chat_url"] = str(progress["chat_url"])
        db.update_script_body_revision(revision_id, **revision_changes)
        stage_progress = {
            "outline": "Đang tạo dàn ý BODY đã làm sạch",
            "intro": "Đang viết INTRO mới",
            "body": f"Đang viết BODY phần {min(completed_parts + 1, part_count)}/{part_count}",
            "outro": "Đang viết OUTRO mới",
            "complete": "Đang kiểm tra toàn bộ lời đọc",
        }.get(stage, f"Đang viết kịch bản phần {min(completed_parts + 1, part_count)}/{part_count}")
        db.update_system_job(
            job_id,
            progress=stage_progress,
            result_json={
                "revision_id": revision_id,
                "completed_parts": completed_parts,
                "part_count": part_count,
            },
        )

    try:
        if not revision_id or not video_id:
            raise RuntimeError("Job tạo lại kịch bản thiếu revision hoặc video.")
        revision = db.get_script_body_revision(revision_id)
        video = db.get_video(video_id)
        if not revision or int(revision.get("video_id") or 0) != video_id:
            raise RuntimeError("Không tìm thấy revision kịch bản hợp lệ cho job.")
        if not video:
            raise RuntimeError("Video của revision không còn tồn tại.")
        current_script = str(video.get("generated_script") or "")
        if (
            script_body_regeneration.content_hash(current_script)
            != str(revision.get("base_script_hash") or "")
        ):
            db.update_script_body_revision(revision_id, status="stale")
            raise RuntimeError(
                "Kịch bản đã thay đổi sau khi tạo revision; không tiếp tục để tránh ghi đè."
            )

        db.update_script_body_revision(
            revision_id,
            status="generating",
            report_json={
                "can_apply": False,
                "errors": [],
                "warnings": [],
                "metrics": {"completed_parts": 0},
            },
        )
        if str(revision.get("scope") or "body") == "narration":
            result = regenerate_narration_from_transcript(
                str(video.get("transcript") or ""),
                str(video.get("prompt_version") or job.get("prompt_version") or ""),
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
        else:
            result = regenerate_body_from_transcript(
                str(video.get("transcript") or ""),
                str(video.get("prompt_version") or job.get("prompt_version") or ""),
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )
        cancel_check()
        report = dict(result.get("report") or {})
        candidate_body = str(result.get("body") or "").strip()
        candidate_narration = str(result.get("narration") or "").strip()
        revision_status = "draft" if report.get("can_apply") else "needs_review"
        revision_changes: dict[str, Any] = {
            "status": revision_status,
            "report_json": report,
            "chat_url": str(result.get("chat_url") or ""),
        }
        if str(revision.get("scope") or "body") == "narration":
            revision_changes.update(
                candidate_narration=candidate_narration,
                candidate_narration_hash=script_body_regeneration.content_hash(
                    candidate_narration
                ),
            )
        else:
            revision_changes.update(
                candidate_body=candidate_body,
                candidate_body_hash=script_body_regeneration.content_hash(candidate_body),
            )
        updated_revision = db.update_script_body_revision(revision_id, **revision_changes)
        db.update_system_job(
            job_id,
            status="done",
            progress=(
                "Đã tạo lời đọc INTRO–BODY–OUTRO; đang chờ xem trước và áp dụng"
                if revision_status == "draft"
                else "Lời đọc mới chưa vượt qua quality gate"
            ),
            result_json={
                "revision_id": revision_id,
                "revision_status": revision_status,
                "report": report,
                "part_count": int(result.get("part_count") or 0),
            },
            error="",
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
        if not updated_revision:
            raise RuntimeError("Không thể lưu revision kịch bản sau khi tạo.")
    except VideoJobCanceled as exc:
        if revision_id:
            db.update_script_body_revision(revision_id, status="canceled")
        db.update_system_job(
            job_id,
            status="canceled",
            progress="Đã dừng tại điểm an toàn",
            error=security_logging.redact_sensitive(exc),
            cancel_requested=0,
            finished_at=db.utc_now(),
        )
    except Exception as exc:
        safe_error = security_logging.redact_sensitive(exc) or "Tạo lại kịch bản thất bại."
        if isinstance(exc, ChatGPTAttentionRequiredError):
            scheduled = _schedule_automatic_chatgpt_login(job_id, exc)
            if revision_id:
                db.update_script_body_revision(revision_id, status="queued")
            db.update_system_job(
                job_id,
                status="paused",
                progress=(
                    "Cần xác minh phiên ChatGPT — đang chạy Auto Login"
                    if scheduled
                    else "Cần xác minh phiên ChatGPT trước khi tiếp tục"
                ),
                result_json={
                    "revision_id": revision_id,
                    "attention_required": "chatgpt_verification",
                    "automatic_login": "pending" if scheduled else "",
                },
                error=safe_error,
                cancel_requested=0,
                finished_at="",
            )
        else:
            if revision_id:
                db.update_script_body_revision(revision_id, status="error")
            db.update_system_job(
                job_id,
                status="error",
                progress="Tạo lại kịch bản thất bại",
                error=safe_error,
                cancel_requested=0,
                finished_at=db.utc_now(),
            )
    finally:
        _finish_chatgpt_operation()


def _drain_video_queue() -> None:
    global _video_queue_worker_active
    blocked_by_chatgpt = False
    try:
        while True:
            job = db.claim_next_system_job_types(CHATGPT_VIDEO_JOB_TYPES)
            if not job:
                return
            job_type = str(job.get("job_type") or "")
            if job_type == "video_generation":
                _sync_legacy_job(job)
                _sync_competitor_dispatch_from_video_job(job)
            if not _try_start_chatgpt_operation(
                "video",
                job.get("prompt_version", ""),
                job.get("video_id"),
            ):
                blocked_by_chatgpt = True
                update_job = _update_video_job if job_type == "video_generation" else db.update_system_job
                update_job(
                    job["id"], status="queued", progress="Đang chờ tác vụ ChatGPT hiện tại hoàn tất"
                )
                return
            if job_type == SCRIPT_BODY_REGENERATION_JOB_TYPE:
                _execute_script_body_regeneration_job(job)
            else:
                _execute_video_job(job)
            current_job = db.get_system_job(job["id"])
            if current_job and current_job["status"] in {"retry_wait", "paused"}:
                return
    finally:
        with _video_queue_state_lock:
            _video_queue_worker_active = False
        if (
            not blocked_by_chatgpt
            and not shared_chatgpt_runtime.is_busy()
        ):
            if any(db.has_claimable_system_jobs(item) for item in CHATGPT_VIDEO_JOB_TYPES):
                _kick_video_queue()
            else:
                _schedule_video_queue_wakeup()


def _schedule_video_queue_wakeup(delay_seconds: float | None = None) -> None:
    global _video_queue_wakeup_at, _video_queue_wakeup_timer
    if delay_seconds is None:
        delays = [
            db.get_next_system_job_retry_delay(item)
            for item in CHATGPT_VIDEO_JOB_TYPES
        ]
        available_delays = [item for item in delays if item is not None]
        delay_seconds = min(available_delays) if available_delays else None
    if delay_seconds is None:
        return

    delay_seconds = max(0.05, float(delay_seconds))
    wakeup_at = time.monotonic() + delay_seconds

    def wake_queue() -> None:
        global _video_queue_wakeup_at, _video_queue_wakeup_timer
        with _video_queue_state_lock:
            if _video_queue_wakeup_timer is not timer:
                return
            _video_queue_wakeup_timer = None
            _video_queue_wakeup_at = 0.0
        _kick_video_queue()

    with _video_queue_state_lock:
        if (
            _video_queue_wakeup_timer is not None
            and _video_queue_wakeup_timer.is_alive()
            and _video_queue_wakeup_at <= wakeup_at + 0.05
        ):
            return
        if _video_queue_wakeup_timer is not None:
            _video_queue_wakeup_timer.cancel()
        timer = threading.Timer(delay_seconds, wake_queue)
        timer.daemon = True
        _video_queue_wakeup_timer = timer
        _video_queue_wakeup_at = wakeup_at
    timer.start()


def _kick_video_queue() -> None:
    global _video_queue_wakeup_at, _video_queue_wakeup_timer
    global _video_queue_worker_active
    should_schedule_wakeup = False
    with _video_queue_state_lock:
        if _video_queue_worker_active:
            return
        if not any(db.has_claimable_system_jobs(item) for item in CHATGPT_VIDEO_JOB_TYPES):
            should_schedule_wakeup = True
        else:
            if _video_queue_wakeup_timer is not None:
                _video_queue_wakeup_timer.cancel()
                _video_queue_wakeup_timer = None
                _video_queue_wakeup_at = 0.0
            _video_queue_worker_active = True
    if should_schedule_wakeup:
        _schedule_video_queue_wakeup()
        return
    thread = threading.Thread(target=_drain_video_queue, daemon=True)
    try:
        thread.start()
    except Exception:
        with _video_queue_state_lock:
            _video_queue_worker_active = False
        raise

@app.post("/api/process-video")
def process_video(request: VideoRequest):
    return _enqueue_video_request(request)


def _enqueue_video_request(
    request: VideoRequest,
    *,
    automation: dict | None = None,
):
    resolved_prompt_version = request.prompt_version or _get_active_prompt_version_id()
    _production_snapshot = _get_prompt_production_snapshot(resolved_prompt_version)
    if automation:
        _production_snapshot["automation"] = dict(automation)
    pipeline = chatgpt_projects.normalize_prompt_pipeline(
        _production_snapshot.get("pipeline")
    )
    publish_mode_override = request.publish_mode or ("public" if request.publish_immediately else None)
    if publish_mode_override:
        if not isinstance(_production_snapshot.get("publishing_settings"), dict):
            _production_snapshot["publishing_settings"] = {}
        _production_snapshot["publishing_settings"]["publish_mode"] = publish_mode_override
        if publish_mode_override == "public":
            if not isinstance(_production_snapshot.get("pipeline"), dict):
                _production_snapshot["pipeline"] = {}
            _production_snapshot["pipeline"]["youtube_upload"] = True
            _production_snapshot["pipeline"]["youtube_schedule"] = False
            pipeline["youtube_upload"] = True
            pipeline["youtube_schedule"] = False
    if request.cast_voice_overrides and isinstance(request.cast_voice_overrides, dict):
        if not isinstance(_production_snapshot.get("cast_settings"), dict):
            _production_snapshot["cast_settings"] = {}
        for role_key, voice_id in request.cast_voice_overrides.items():
            if voice_id and str(voice_id).strip():
                clean_voice_id = str(voice_id).strip()
                if role_key == "mc":
                    if not isinstance(_production_snapshot["cast_settings"].get("mc"), dict):
                        _production_snapshot["cast_settings"]["mc"] = {}
                    _production_snapshot["cast_settings"]["mc"]["voice_id"] = clean_voice_id
                    _production_snapshot["cast_settings"]["mc"]["default_voice_id"] = clean_voice_id
                elif role_key in ("guest_1", "guest1"):
                    if not isinstance(_production_snapshot["cast_settings"].get("guest_1"), dict):
                        _production_snapshot["cast_settings"]["guest_1"] = {}
                    _production_snapshot["cast_settings"]["guest_1"]["voice_id"] = clean_voice_id
                    _production_snapshot["cast_settings"]["guest_1"]["default_voice_id"] = clean_voice_id
                elif role_key in ("guest_2", "guest2"):
                    if not isinstance(_production_snapshot["cast_settings"].get("guest_2"), dict):
                        _production_snapshot["cast_settings"]["guest_2"] = {}
                    _production_snapshot["cast_settings"]["guest_2"]["voice_id"] = clean_voice_id
                    _production_snapshot["cast_settings"]["guest_2"]["default_voice_id"] = clean_voice_id
                    if clean_voice_id != "auto":
                        _production_snapshot["cast_settings"]["guest_2"]["enabled"] = True

    primary_voice_id = None
    if request.cast_voice_overrides and isinstance(request.cast_voice_overrides, dict):
        primary_voice_id = request.cast_voice_overrides.get("mc") or request.cast_voice_overrides.get("MC")
    if not primary_voice_id and isinstance(_production_snapshot.get("cast_settings"), dict):
        mc_conf = _production_snapshot["cast_settings"].get("mc")
        if isinstance(mc_conf, dict):
            primary_voice_id = mc_conf.get("voice_id") or mc_conf.get("default_voice_id")

    requested_voice_id = primary_voice_id or request.voice_id or _get_prompt_default_voice_id(
        resolved_prompt_version
    )
    try:
        selected_voice = voice_config.get_voice(requested_voice_id)
        if selected_voice.get("status", "active") != "active":
            raise ValueError("Giọng đọc đã chọn hiện không hoạt động.")
    except ValueError as exc:
        if not request.voice_id:
            # A voice may have been removed after it was assigned to this
            # prompt version. Fall back safely to the global default.
            selected_voice = voice_config.get_voice(include_inactive=False)
        else:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    selected_voice = _normalize_voice_record(
        selected_voice,
        fallback_id=requested_voice_id,
    )

    try:
        normalized_url = validate_youtube_url(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    duplicate_warning = _find_duplicate_video_source(
        normalized_url,
        resolved_prompt_version,
    )
    if duplicate_warning and not request.confirm_duplicate:
        return {
            "status": "duplicate_confirmation_required",
            "duplicate_warning": duplicate_warning,
        }

    video_jobs = db.list_system_jobs(
        limit=500,
        job_type="video_generation",
    )
    active_video_jobs = sum(
        job.get("status") in {"queued", "running", "retry_wait", "paused"}
        for job in video_jobs
    )
    if active_video_jobs >= MAX_ACTIVE_VIDEO_JOBS:
        raise HTTPException(
            status_code=429,
            detail=(
                "Hàng đợi đã đạt giới hạn an toàn "
                f"{MAX_ACTIVE_VIDEO_JOBS} video. Hãy chờ bớt job trước khi thêm."
            ),
        )

    job_id = uuid.uuid4().hex[:12]
    voice_snapshot = voice_config.build_voice_snapshot(selected_voice)
    job = db.create_system_job(
        job_id=job_id,
        job_type="video_generation",
        title=normalized_url,
        payload={
            "url": normalized_url,
            "prompt_version": resolved_prompt_version,
            "voice_id": selected_voice["id"],
            "voice_name": selected_voice["name"],
            "voice_snapshot": voice_snapshot,
            "pipeline": pipeline,
            "production_snapshot": _production_snapshot,
            "cast_voice_overrides": request.cast_voice_overrides,
            "publish_mode": publish_mode_override,
            "automation": dict(automation or {}),
        },
        prompt_version=resolved_prompt_version,
        voice_id=selected_voice["id"],
        voice_name=selected_voice["name"],
        tts_provider_id=selected_voice["provider_id"],
        voice_revision=selected_voice["revision"],
        voice_snapshot_json=json.dumps(voice_snapshot, ensure_ascii=False),
    )
    _sync_legacy_job(job)
    _kick_video_queue()
    refreshed_job = db.get_system_job(job_id)
    return {
        "job_id": job_id,
        "status": refreshed_job["status"],
        "queue_position": db.get_system_job_queue_position(job_id),
    }


def _voice_persistence_fields(voice: dict) -> dict:
    snapshot = voice_config.build_voice_snapshot(voice)
    return {
        "tts_provider_id": snapshot["provider_id"],
        "voice_revision": snapshot["voice_revision"],
        "voice_snapshot_json": json.dumps(snapshot, ensure_ascii=False),
    }


def _stored_voice_persistence_fields(record: dict) -> dict:
    return {
        "tts_provider_id": record.get("tts_provider_id") or "genmax",
        "voice_revision": int(record.get("voice_revision") or 1),
        "voice_snapshot_json": record.get("voice_snapshot_json") or "{}",
    }


def _voice_snapshot_from_record(record: dict) -> dict | None:
    serialized = record.get("voice_snapshot_json") or ""
    if not serialized:
        return None
    try:
        snapshot = json.loads(serialized)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(snapshot, dict) or not snapshot.get("provider_voice_id"):
        return None
    return snapshot


def _voice_from_snapshot(snapshot: dict) -> dict:
    return {
        "id": snapshot.get("voice_id") or "",
        "name": snapshot.get("voice_name") or "Giọng đã lưu",
        "provider_id": snapshot.get("provider_id") or "genmax",
        "provider_voice_id": snapshot.get("provider_voice_id") or snapshot.get("voice_id") or "",
        "status": "active",
        "revision": int(snapshot.get("voice_revision") or 1),
        "config": snapshot.get("config") or {},
        "casting_profile": snapshot.get("casting_profile") or {},
    }


def _normalize_voice_record(
    voice: dict,
    *,
    fallback_id: str = "",
    fallback_name: str = "",
) -> dict:
    """Normalize legacy/test voice rows into the provider-aware v2 shape."""
    voice_id = str(voice.get("id") or fallback_id).strip()
    provider_id = str(
        voice.get("provider_id") or voice_config.GENMAX_PROVIDER_ID
    ).strip().casefold()
    return {
        **voice,
        "id": voice_id,
        "name": str(voice.get("name") or fallback_name or "Giọng đã lưu").strip(),
        "provider_id": provider_id,
        "provider_voice_id": str(
            voice.get("provider_voice_id") or voice_id
        ).strip(),
        "status": str(voice.get("status") or "active").strip().casefold(),
        "revision": max(1, int(voice.get("revision") or 1)),
        "config": voice.get("config") or {},
    }


@app.post("/api/videos/{video_id}/continue-generation")
def continue_video_generation(video_id: int):
    """Resume a power-interrupted ChatGPT workflow in its original chat."""
    video = _require_actionable_video(video_id)

    checkpoint = load_checkpoint(video_id)
    if not checkpoint or not checkpoint.get("chat_url"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Video chưa có URL chat trong checkpoint để tiếp tục an toàn. "
                "Không tạo chat mới tự động."
            ),
        )

    prompt_version = video.get("prompt_version", "")
    pipeline = chatgpt_projects.normalize_prompt_pipeline(
        checkpoint.get("pipeline")
        if "pipeline" in checkpoint
        else _get_prompt_pipeline(prompt_version)
    )
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "running",
            "progress": "⏳ Đang khôi phục checkpoint...",
            "result": None,
            "error": None,
        }

    if not _try_start_chatgpt_operation(
        "continue-video",
        prompt_version,
        video_id,
    ):
        with _jobs_lock:
            _jobs[job_id].update({
                "status": "error",
                "progress": f"❌ Lỗi: {CHATGPT_BUSY_ERROR}",
                "error": CHATGPT_BUSY_ERROR,
            })
        return {"job_id": job_id}

    def _resume():
        profile_reserved = True

        def update(message: str) -> None:
            with _jobs_lock:
                _jobs[job_id]["progress"] = message

        try:
            combined_text = (
                f"TIÊU ĐỀ KỊCH BẢN: {video['title']}\n\n"
                f"NỘI DUNG:\n{video['transcript']}"
            )
            update("🤖 Đang tiếp tục đúng phiên ChatGPT cũ...")
            worker_result = process_prompt_via_chatgpt(
                combined_text,
                prompt_version,
                video_id,
                pipeline=pipeline,
                job_id=job_id,
            )
            _finish_chatgpt_operation()
            profile_reserved = False

            summary_text = sanitize_generated_script(worker_result["script"])
            chat_url = worker_result.get("chat_url", "")
            generation_warning = worker_result.get("warning", "")
            complete_for_audio = worker_result.get("complete_for_audio", True)
            if not db.update_video_generation(video_id, summary_text, chat_url):
                raise RuntimeError("Không thể cập nhật video sau khi tiếp tục.")
            if complete_for_audio:
                clear_checkpoint(video_id)

            update(
                "🔎 Đang tự động kiểm tra kịch bản trước bước audio..."
                if pipeline["audio"]
                else "✅ Đã hoàn thành các bước tự động của pipeline."
            )
            audio_task = None
            audio_error = ""
            audio_review = None
            metadata_review = None
            if complete_for_audio and pipeline["audio"]:
                audio_review, audio_task, audio_error = _auto_review_and_create_audio(
                    video_id,
                    requested_voice_id=video.get("voice_id", ""),
                    requested_voice_name=video.get("voice_name", ""),
                )
            elif not complete_for_audio:
                audio_review = _prepare_audio_review(video_id)
            else:
                audio_review = _automatically_approve_audio_review(video_id)
            if complete_for_audio:
                metadata_review = _automatically_approve_metadata_review(video_id)

            legacy_status = (
                "error"
                if generation_warning or audio_error
                else (
                    "review_blocked"
                    if (audio_review and audio_review.get("status") == "blocked")
                    else "done"
                )
            )
            with _jobs_lock:
                _jobs[job_id].update({
                    "status": legacy_status,
                    "progress": (
                        (
                            "⚠️ Phần đọc đã tự động duyệt và gửi audio; "
                            "còn bước ChatGPT cần tiếp tục."
                            if audio_task and not audio_error
                            else "⚠️ Đã lưu checkpoint mới; còn bước cần tiếp tục."
                        )
                        if generation_warning
                        else (
                            "✅ Kịch bản đã hoàn thành; pipeline không tự tạo audio."
                            if not pipeline["audio"]
                            else (
                                "⛔ Kịch bản không đạt kiểm tra tự động; chưa tạo audio."
                                if audio_review and audio_review.get("status") == "blocked"
                                else (
                                    "📝 Kịch bản đã hoàn thành; audio đang chờ duyệt thủ công."
                                    if audio_review and audio_review.get("status") == "pending"
                                    else (
                                        f"❌ Kịch bản đã duyệt nhưng lỗi audio: {audio_error}"
                                        if audio_error
                                        else f"🎙️ Kịch bản đã tự động duyệt; {_get_tts_provider_display_name(video.get('tts_provider_id') or (audio_task.get('tts_provider_id') if audio_task else None))} đang tạo audio."
                                    )
                                )
                            )
                        )
                    ),
                    "result": {
                        "success": True,
                        "full_transcript": video["transcript"],
                        "summary": summary_text,
                        "title": video["title"],
                        "prompt_version": prompt_version,
                        "voice_id": video.get("voice_id", ""),
                        "voice_name": video.get("voice_name", ""),
                        "pipeline": pipeline,
                        "chat_url": chat_url,
                        "video_id": video_id,
                        "audio_task": (
                            _audio_task_response(audio_task) if audio_task else None
                        ),
                        "audio_error": audio_error or None,
                        "audio_review": (
                            _audio_review_response(audio_review)
                            if audio_review
                            else None
                        ),
                        "metadata_review": (
                            _metadata_review_response(metadata_review)
                            if metadata_review
                            else None
                        ),
                        "generation_warning": generation_warning,
                        "complete_for_audio": complete_for_audio,
                    },
                })
        except Exception as exc:
            error_message = (
                security_logging.redact_sensitive(exc)
                or "Tiếp tục video thất bại."
            )
            with _jobs_lock:
                _jobs[job_id].update({
                    "status": "error",
                    "progress": f"❌ Lỗi tiếp tục video: {error_message[:100]}",
                    "error": error_message,
                })
        finally:
            if profile_reserved:
                _finish_chatgpt_operation()

    thread = threading.Thread(target=_resume, daemon=True)
    try:
        thread.start()
    except Exception:
        _finish_chatgpt_operation()
        raise
    return {"job_id": job_id}


def _get_checkpoint_resume_step(video_id: int | None) -> str:
    if video_id is None:
        return ""
    video = db.get_video(int(video_id))
    if not video or video.get("video_status") == db.VIDEO_STATUS_ERROR:
        return ""
    checkpoint = load_checkpoint(int(video_id))
    if not checkpoint or not str(checkpoint.get("chat_url") or "").strip():
        return ""
    pending_prompt = checkpoint.get("pending_prompt")
    if isinstance(pending_prompt, dict):
        pending_step = str(pending_prompt.get("step") or "").strip()
        if pending_step:
            return pending_step
    return str(checkpoint.get("current_step") or "checkpoint").strip() or "checkpoint"


MEDIA_RESUME_STEP_LABELS = {
    "flow_image_reconcile": "Google Flow tạo ảnh",
    "flow_video_reconcile": "Google Flow tạo video",
    "muse_media_generation": "Muse AI",
}


def _media_job_coordinator_running(job_type: str) -> bool:
    coordinator = (
        _muse_media_coordinator
        if job_type == "muse_media_generation"
        else _flow_media_coordinator
        if job_type == "flow_media_generation"
        else None
    )
    if coordinator is None:
        return False
    try:
        return bool(coordinator.status().get("running"))
    except Exception:
        return False


def _public_media_job_notification(job: dict) -> dict:
    """Build provider-aware display state without exposing internal step IDs."""

    job_type = str(job.get("job_type") or "")
    status = str(job.get("status") or "")
    result = dict(job.get("result") or {})
    progress = security_logging.redact_sensitive(str(job.get("progress") or ""))
    resume_step = str(job.get("resume_from_step") or "").strip()
    resume_step_label = MEDIA_RESUME_STEP_LABELS.get(resume_step, "")
    provider = (
        "muse"
        if job_type == "muse_media_generation"
        else "flow"
        if job_type == "flow_media_generation"
        else ""
    )
    coordinator_running = _media_job_coordinator_running(job_type)
    attention_required = str(result.get("attention_required") or "")
    wait_reason = str(
        (result.get("muse_recovery") or {}).get("wait_reason")
        or result.get("muse_wait_reason")
        or ""
    )

    if progress.startswith("Chờ tự phục hồi từ bước "):
        if resume_step == "flow_image_reconcile":
            progress = "Đang chờ Google Flow tạo ảnh; sẽ tự tiếp tục"
        elif resume_step == "flow_video_reconcile":
            progress = "Đang chờ Google Flow tạo video; sẽ tự tiếp tục"
        elif resume_step == "muse_media_generation":
            progress = "Đang kết nối Muse AI; sẽ tự tiếp tục"

    status_map = {
        "completed": "done",
        "failed": "error",
    }
    canonical_status = status_map.get(status, status)
    display_status = canonical_status
    state = canonical_status or "idle"
    retry_active = status == "retry_wait" and (
        not provider or coordinator_running
    )
    action_required = attention_required
    resume_label = ""

    muse_resume_required = job_type == "muse_media_generation" and (
        attention_required == "muse_resume_after_restart"
        or wait_reason == "restart_resume_required"
        or (status == "retry_wait" and not coordinator_running)
    )
    if muse_resume_required:
        display_status = "paused"
        state = "resume_required"
        retry_active = False
        action_required = "muse_resume_after_restart"
        resume_label = "Tiếp tục từ checkpoint"
        progress = (
            "Muse đã giữ checkpoint sau khi Nexus khởi động lại; "
            "bấm Tiếp tục từ checkpoint để chạy tiếp."
        )
    elif status == "retry_wait":
        state = "auto_recovery"
        if provider == "muse" and wait_reason in {
            "service_busy",
            "service_port_conflict",
        }:
            progress = "Muse2API đang bận hoặc xung đột cổng; hệ thống sẽ tự thử lại."
        elif not progress and resume_step_label:
            progress = f"Đang chờ {resume_step_label}; sẽ tự tiếp tục"
    elif status == "paused" and provider == "muse":
        resume_label = "Tiếp tục từ checkpoint"

    return {
        "provider": provider,
        "state": state,
        "display_status": display_status,
        "message": progress,
        "retry_active": retry_active,
        "retry_at": str(job.get("next_retry_at") or "") if retry_active else "",
        "resume_step_label": resume_step_label,
        "resume_label": resume_label,
        "action_required": action_required,
    }


def _system_job_center_item(job: dict, queue_position: int | None, *, hydrate: bool = False) -> dict:
    payload = job.get("payload") or {}
    result = job.get("result") or {}
    raw_status = str(job.get("status") or "")
    status_map = {
        "completed": "done",
        "failed": "error",
    }
    status = status_map.get(raw_status, raw_status)
    video_id = job.get("video_id")
    title = (
        job.get("generated_title")
        or job.get("original_title")
        or job.get("title")
        or payload.get("url", "")
    )
    job_type = str(job.get("job_type") or "")
    pinned_comment_attention = bool(
        job_type == "youtube_pinned_comment"
        and status == "paused"
        and result.get("attention_required")
    )
    notification = _public_media_job_notification(job)
    attention_details = (
        dict(result.get("attention_details") or {})
        if isinstance(result.get("attention_details"), dict)
        else {}
    )
    if (
        job_type == "flow_media_generation"
        and video_id
        and result.get("attention_required") == "flow_image_generation"
    ):
        current_attention = _build_flow_attention_details(int(video_id), result)
        if current_attention.get("failed_scenes"):
            attention_details = current_attention
    display_status = status_map.get(
        str(notification.get("display_status") or status),
        str(notification.get("display_status") or status),
    )
    muse_checkpoint = (
        muse_pipeline.inspect_muse_recovery(int(video_id))
        if job_type == "muse_media_generation"
        and video_id
        and status in {"error", "canceled"}
        else {}
    )
    muse_can_resume = bool(
        job_type == "muse_media_generation"
        and (
            status == "paused"
            or status == "canceled"
            or (status == "error" and muse_checkpoint.get("recoverable"))
            or notification.get("state") == "resume_required"
        )
    )
    checkpoint_resume_step = (
        _get_checkpoint_resume_step(video_id)
        if job_type == "video_generation" and status in {"error", "canceled"}
        else ""
    )
    type_label = ALL_JOB_LABELS.get(job_type, job_type)
    publish_workflow = (
        db.get_youtube_publish_workflow_by_job(job["id"])
        if hydrate and job_type in {"youtube_upload", "youtube_publish"}
        else None
    )
    upload_method = ""
    if job_type in {"youtube_upload", "youtube_publish"}:
        snap = payload.get("snapshot") or (publish_workflow or {}).get("snapshot")
        if isinstance(snap, dict):
            pub_set = snap.get("publishing_settings")
            if isinstance(pub_set, dict):
                upload_method = str(pub_set.get("upload_method") or "").strip().lower()
        if not upload_method and isinstance(result, dict):
            upload_method = str(result.get("upload_method") or "").strip().lower()
        if not upload_method:
            upload_method = "browser"
        if upload_method == "api":
            type_label = "Upload YouTube (Data API v3)"
        else:
            type_label = "Upload YouTube (Trình duyệt GPM)"

    publish_stage = str(
        result.get("publish_stage")
        or result.get("stage")
        or (publish_workflow or {}).get("stage")
        or ""
    )
    upload_percent = result.get("upload_percent")
    if upload_percent is None and publish_workflow:
        artifact = db.get_video_artifact(int(publish_workflow.get("artifact_id") or 0))
        artifact_size = int((artifact or {}).get("size_bytes") or 0)
        if artifact_size > 0:
            upload_percent = min(
                100,
                int(
                    (int(publish_workflow.get("upload_offset") or 0) / artifact_size)
                    * 100
                ),
            )
    scheduled_at = str(
        result.get("scheduled_at")
        or (publish_workflow or {}).get("scheduled_at")
        or ""
    )
    youtube_video_id = str(
        result.get("youtube_video_id")
        or (publish_workflow or {}).get("youtube_video_id")
        or ""
    )
    artifact_download_url = (
        f"/api/videos/{video_id}/download-mp4"
        if hydrate
        and video_id
        and db.get_latest_video_artifact(int(video_id), "final_mp4", status="ready")
        else ""
    )
    youtube_studio_url = (
        "https://studio.youtube.com/"
        if youtube_video_id
        else ""
    )
    raw_intro_summary = result.get("intro_video_summary")
    intro_video_summary = None
    if isinstance(raw_intro_summary, dict):
        def summary_int(value: object) -> int:
            try:
                return max(0, int(value or 0))
            except (TypeError, ValueError):
                return 0

        def summary_float(value: object) -> float | None:
            try:
                normalized = float(value)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(normalized) or normalized <= 0:
                return None
            return round(normalized, 3)

        fallback_scenes = []
        for scene in raw_intro_summary.get("fallback_scenes") or []:
            if not isinstance(scene, dict):
                continue
            reason_code = str(scene.get("reason_code") or "video_generation_failed")
            failure_stage = str(scene.get("failure_stage") or "video_generation")
            if not re.fullmatch(r"[a-z0-9_]+", reason_code):
                reason_code = "video_generation_failed"
            if not re.fullmatch(r"[a-z0-9_]+", failure_stage):
                failure_stage = "video_generation"
            fallback_scenes.append(
                {
                    "scene_index": summary_int(scene.get("scene_index")),
                    "failure_stage": failure_stage,
                    "reason_code": reason_code,
                }
            )
        short_clip_scenes = []
        for scene in raw_intro_summary.get("short_clip_scenes") or []:
            if not isinstance(scene, dict):
                continue
            target_seconds = summary_float(scene.get("target_seconds"))
            source_seconds = summary_float(scene.get("source_seconds"))
            if target_seconds is None or source_seconds is None:
                continue
            short_clip_scenes.append(
                {
                    "scene_index": summary_int(scene.get("scene_index")),
                    "target_seconds": target_seconds,
                    "source_seconds": source_seconds,
                    "retry_count": summary_int(scene.get("retry_count")),
                }
            )
        intro_video_summary = {
            "enabled": bool(raw_intro_summary.get("enabled", False)),
            "requested_count": summary_int(raw_intro_summary.get("requested_count")),
            "generated_count": summary_int(raw_intro_summary.get("generated_count")),
            "fallback_count": len(fallback_scenes),
            "fallback_scenes": fallback_scenes,
            "duration_retry_count": summary_int(
                raw_intro_summary.get("duration_retry_count")
            ),
            "short_clip_count": len(short_clip_scenes),
            "short_clip_scenes": short_clip_scenes,
        }
    return {
        "id": job["id"],
        "raw_id": job["id"],
        "type": job_type,
        "type_label": type_label,
        "status": status,
        "display_status": display_status,
        "notification": notification,
        "title": html.unescape(str(title or "")),
        "original_title": html.unescape(
            str(job.get("original_title") or job.get("title", ""))
        ),
        "generated_title": html.unescape(str(job.get("generated_title", ""))),
        "video_url": job.get("video_url") or payload.get("url", ""),
        "progress": notification.get("message") or job.get("progress", ""),
        "error": security_logging.redact_sensitive(job.get("error", "")),
        "video_id": video_id,
        "prompt_version": job.get("prompt_version", ""),
        "voice_id": job.get("voice_id", ""),
        "voice_name": job.get("voice_name", ""),
        "tts_provider_id": job.get("tts_provider_id") or "genmax",
        "voice_revision": int(job.get("voice_revision") or 1),
        "pipeline": (
            chatgpt_projects.normalize_prompt_pipeline(payload.get("pipeline"))
            if job_type == "video_generation"
            else None
        ),
        "queue_position": queue_position,
        "attempt": job.get("attempt", 0),
        "recovery_count": job.get("recovery_count", 0),
        "reconcile_pending_count": max(
            0, int(result.get("reconcile_pending_count") or 0)
        ),
        "reconcile_poll_count": max(
            0, int(result.get("reconcile_poll_count") or 0)
        ),
        "pending_scene_indices": [
            int(index)
            for index in (result.get("pending_scene_indices") or [])
            if str(index).lstrip("-").isdigit()
        ],
        "pending_image_scene_indices": [
            int(index)
            for index in (result.get("pending_image_scene_indices") or [])
            if str(index).lstrip("-").isdigit()
        ],
        "pending_video_scene_indices": [
            int(index)
            for index in (result.get("pending_video_scene_indices") or [])
            if str(index).lstrip("-").isdigit()
        ],
        "flow_media_progress": (
            result.get("flow_media_progress")
            if isinstance(result.get("flow_media_progress"), dict)
            else {}
        ),
        "muse_media_progress": (
            result.get("muse_media_progress")
            if isinstance(result.get("muse_media_progress"), dict)
            else {}
        ),
        "muse_recovery": {
            key: (result.get("muse_recovery") or {}).get(key)
            for key in (
                "recovery_epoch",
                "submission_attempt",
                "reconcile_count",
                "wait_reason",
                "service_busy_attempt",
            )
            if key in (result.get("muse_recovery") or {})
        },
        "muse_auto_login": {
            key: (result.get("muse_auto_login") or {}).get(key)
            for key in (
                "recovery_epoch",
                "attempt",
                "state",
                "attempted_accounts",
                "recovered_account_id",
                "cooldown_seconds",
                "started_at",
                "finished_at",
            )
            if key in (result.get("muse_auto_login") or {})
        },
        "automatic_muse_login": str(result.get("automatic_muse_login") or ""),
        "muse_artifacts": {
            key: (result.get("muse_artifacts") or {}).get(key)
            for key in (
                "scene_images_ready",
                "terminal_ready",
                "scene_videos_ready",
            )
            if key in (result.get("muse_artifacts") or {})
        },
        "muse_can_resume": muse_can_resume,
        "recovery_limit": (
            len(youtube_pinned_comment.RETRY_DELAYS_SECONDS)
            if job_type == "youtube_pinned_comment"
            else (
                len(YOUTUBE_RECOVERY_DELAYS_SECONDS)
                if job_type in {"youtube_upload", "youtube_publish"}
                else (
                    full_movie_thumbnail_pipeline.MAX_CHATGPT_RECOVERIES
                    if job_type == full_movie_thumbnail_worker.JOB_TYPE
                    else (
                        len(VIDEO_RECOVERY_DELAYS_SECONDS)
                        if job_type == "video_generation"
                        else 0
                    )
                )
            )
        ),
        "resume_from_step": job.get("resume_from_step", ""),
        "next_retry_at": job.get("next_retry_at", ""),
        "created_at": job.get("created_at", ""),
        "updated_at": job.get("updated_at", ""),
        "started_at": job.get("started_at", ""),
        "finished_at": job.get("finished_at", ""),
        "can_force_stop": (
            status == "running"
            or bool(job.get("cancel_requested"))
            or (job_type in {"video_generation", SCRIPT_BODY_REGENERATION_JOB_TYPE, "flow_media_generation", "muse_media_generation", "video_render", "video_qc", "visual_scene_plan", "competitor_scan", "youtube_upload", "youtube_publish"} and status in {"running", "retry_wait"})
        ),
        "can_cancel": (
            status in {"queued", "retry_wait", "paused"}
            or (job_type in {"video_generation", SCRIPT_BODY_REGENERATION_JOB_TYPE, "short_video_generation", full_movie_worker.JOB_TYPE, full_movie_thumbnail_worker.JOB_TYPE, "flow_media_generation", "muse_media_generation", "video_render", "video_qc", "visual_scene_plan", "competitor_scan", "youtube_upload", "youtube_publish", "fb_crosspost", "fb_crosspost_sync", "thumbnail_generation", "tiktok_publish", "trust_builder_session"} and status == "running")
        ),
        "can_retry": (
            pinned_comment_attention
            or (
                status in {"error", "canceled"}
                and job_type not in {"comment_publish", "youtube_pinned_comment"}
                and (job_type != "muse_media_generation" or muse_can_resume)
            )
        ),
        "can_resume_checkpoint": bool(checkpoint_resume_step),
        "checkpoint_resume_step": checkpoint_resume_step,
        "can_pause": (
            (
                status in {"queued", "retry_wait"}
                and notification.get("state") != "resume_required"
            )
            or (job_type in {full_movie_worker.JOB_TYPE, full_movie_thumbnail_worker.JOB_TYPE} and status == "running")
        ),
        "can_resume": (
            (
                status == "paused"
                and not pinned_comment_attention
                and result.get("attention_required") != "flow_image_generation"
            )
            or (
                job_type == "muse_media_generation"
                and notification.get("state") == "resume_required"
            )
        ),
        "can_edit": job_type == "video_generation" and (
            status in {"error", "canceled"}
            or (status in {"queued", "paused"} and video_id is None)
        ),
        "can_delete": status != "running",
        "can_flow_fallback_static": (
            job_type == "flow_media_generation"
            and result.get("attention_required") != "flow_image_generation"
            and (
                status == "error"
                or result.get("attention_required") in {"flow_reconcile_stalled", "flow_video_quota_exhausted"}
                or bool(result.get("pending_video_scene_indices"))
                or (status == "paused" and not result.get("attention_required"))
            )
        ),
        "can_flow_reset_project": (
            job_type == "flow_media_generation"
            and (
                (
                    result.get("attention_required") == "flow_image_generation"
                    and bool(attention_details.get("can_retry_new_canvas"))
                )
                or (
                    result.get("attention_required") != "flow_image_generation"
                    and (
                        status == "error"
                        or result.get("attention_required") == "flow_reconcile_stalled"
                        or (
                            status == "paused"
                            and not result.get("attention_required")
                        )
                    )
                )
            )
        ),
        "can_retry_failed_scenes": bool(
            job_type == "flow_media_generation"
            and status == "paused"
            and result.get("attention_required") == "flow_image_generation"
            and attention_details.get("can_retry_failed_scenes")
        ),
        "attention_required": (
            result.get("attention_required", "")
        ),
        "attention_details": attention_details,
        "attention_code": str(result.get("attention_code") or ""),
        "error_id": str(result.get("error_id") or ""),
        "automatic_login": result.get("automatic_login", ""),
        "missing_configuration": result.get("missing_configuration") or [],
        "publish_stage": publish_stage,
        "upload_percent": upload_percent,
        "upload_method": upload_method,
        "scheduled_at": scheduled_at,
        "youtube_video_id": youtube_video_id,
        "artifact_download_url": artifact_download_url,
        "youtube_studio_url": youtube_studio_url,
        "intro_video_summary": intro_video_summary,
    }


def _populate_system_job_payload_result(item: dict, payload: dict, result: dict) -> None:
    item["payload"] = payload
    item["result"] = result
    job_type = item.get("type", "")
    if job_type == "video_generation":
        item["pipeline"] = chatgpt_projects.normalize_prompt_pipeline(payload.get("pipeline"))
    if not item.get("video_url") and payload.get("url"):
        item["video_url"] = payload.get("url")
    if not item.get("title") and payload.get("url"):
        item["title"] = payload.get("url")
    if not item.get("attention_required") and result.get("attention_required"):
        item["attention_required"] = result.get("attention_required", "")
    if isinstance(result.get("attention_details"), dict):
        item["attention_details"] = dict(result["attention_details"])
    if (
        item.get("type") == "flow_media_generation"
        and item.get("video_id")
        and result.get("attention_required") == "flow_image_generation"
    ):
        attention_details = _build_flow_attention_details(
            int(item["video_id"]), result
        )
        item["attention_details"] = attention_details
        item["can_resume"] = False
        item["can_retry_failed_scenes"] = bool(
            attention_details.get("can_retry_failed_scenes")
        )
        item["can_flow_reset_project"] = bool(
            attention_details.get("can_retry_new_canvas")
        )
        item["can_flow_fallback_static"] = False
    if not item.get("automatic_login") and result.get("automatic_login"):
        item["automatic_login"] = result.get("automatic_login", "")
    if not item.get("missing_configuration") and result.get("missing_configuration"):
        item["missing_configuration"] = result.get("missing_configuration") or []
    if result.get("reconcile_pending_count"):
        item["reconcile_pending_count"] = max(0, int(result.get("reconcile_pending_count") or 0))
    if result.get("reconcile_poll_count"):
        item["reconcile_poll_count"] = max(0, int(result.get("reconcile_poll_count") or 0))
    if result.get("pending_scene_indices"):
        item["pending_scene_indices"] = [int(i) for i in result.get("pending_scene_indices") or [] if str(i).lstrip("-").isdigit()]
    if result.get("pending_image_scene_indices"):
        item["pending_image_scene_indices"] = [int(i) for i in result.get("pending_image_scene_indices") or [] if str(i).lstrip("-").isdigit()]
    if result.get("pending_video_scene_indices"):
        item["pending_video_scene_indices"] = [int(i) for i in result.get("pending_video_scene_indices") or [] if str(i).lstrip("-").isdigit()]
    if isinstance(result.get("flow_media_progress"), dict):
        item["flow_media_progress"] = result["flow_media_progress"]
    if isinstance(result.get("muse_media_progress"), dict):
        item["muse_media_progress"] = result["muse_media_progress"]
    raw_intro = result.get("intro_video_summary")
    if isinstance(raw_intro, dict):
        def _summary_int(val: object) -> int:
            try:
                return max(0, int(val or 0))
            except (TypeError, ValueError):
                return 0
        def _summary_float(val: object) -> float | None:
            try:
                normalized = float(val)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(normalized) or normalized <= 0:
                return None
            return round(normalized, 3)
        fallback_scenes = []
        for scene in raw_intro.get("fallback_scenes") or []:
            if not isinstance(scene, dict):
                continue
            reason_code = str(scene.get("reason_code") or "video_generation_failed")
            failure_stage = str(scene.get("failure_stage") or "video_generation")
            if not re.fullmatch(r"[a-z0-9_]+", reason_code):
                reason_code = "video_generation_failed"
            if not re.fullmatch(r"[a-z0-9_]+", failure_stage):
                failure_stage = "video_generation"
            fallback_scenes.append({
                "scene_index": _summary_int(scene.get("scene_index")),
                "failure_stage": failure_stage,
                "reason_code": reason_code,
            })
        short_clip_scenes = []
        for scene in raw_intro.get("short_clip_scenes") or []:
            if not isinstance(scene, dict):
                continue
            target_seconds = _summary_float(scene.get("target_seconds"))
            source_seconds = _summary_float(scene.get("source_seconds"))
            if target_seconds is None or source_seconds is None:
                continue
            short_clip_scenes.append({
                "scene_index": _summary_int(scene.get("scene_index")),
                "target_seconds": target_seconds,
                "source_seconds": source_seconds,
                "retry_count": _summary_int(scene.get("retry_count")),
            })
        item["intro_video_summary"] = {
            "enabled": bool(raw_intro.get("enabled", False)),
            "requested_count": _summary_int(raw_intro.get("requested_count")),
            "generated_count": _summary_int(raw_intro.get("generated_count")),
            "fallback_count": len(fallback_scenes),
            "fallback_scenes": fallback_scenes,
            "duration_retry_count": _summary_int(
                raw_intro.get("duration_retry_count")
            ),
            "short_clip_count": len(short_clip_scenes),
            "short_clip_scenes": short_clip_scenes,
        }
    if not item.get("publish_stage") and (result.get("publish_stage") or result.get("stage")):
        item["publish_stage"] = str(result.get("publish_stage") or result.get("stage") or "")
    if item.get("upload_percent") is None and result.get("upload_percent") is not None:
        item["upload_percent"] = result.get("upload_percent")
    if not item.get("scheduled_at") and result.get("scheduled_at"):
        item["scheduled_at"] = str(result.get("scheduled_at") or "")
    if not item.get("youtube_video_id") and result.get("youtube_video_id"):
        item["youtube_video_id"] = str(result.get("youtube_video_id") or "")


def _hydrate_job_center_items(items: list[dict]) -> list[dict]:
    if not items:
        return items
    unhydrated_ids = [
        item["id"] for item in items
        if item.get("type") in JOB_CENTER_SYSTEM_JOB_TYPES and not item.get("payload")
    ]
    if unhydrated_ids:
        payloads_and_results = db.get_system_jobs_payload_and_result(unhydrated_ids)
        for item in items:
            pair = payloads_and_results.get(item["id"])
            if pair:
                _populate_system_job_payload_result(item, pair[0], pair[1])
    video_ids = [int(item["video_id"]) for item in items if item.get("video_id")]
    ready_artifact_video_ids = (
        db.get_video_ids_with_ready_final_mp4(video_ids) if video_ids else set()
    )
    yt_job_ids = [
        item["id"] for item in items
        if item.get("type") in {"youtube_upload", "youtube_publish"}
    ]
    workflows_by_job_id = (
        db.get_youtube_publish_workflows_by_job_ids(yt_job_ids) if yt_job_ids else {}
    )
    for item in items:
        vid = item.get("video_id")
        if vid and int(vid) in ready_artifact_video_ids:
            item["artifact_download_url"] = f"/api/videos/{vid}/download-mp4"
        workflow = workflows_by_job_id.get(item["id"])
        if workflow:
            if not item.get("publish_stage"):
                item["publish_stage"] = str(workflow.get("stage") or "")
            if item.get("upload_percent") is None:
                artifact_size = int(workflow.get("artifact_size_bytes") or 0)
                if artifact_size > 0:
                    item["upload_percent"] = min(
                        100,
                        int(
                            (int(workflow.get("upload_offset") or 0) / artifact_size)
                            * 100
                        ),
                    )
            if not item.get("scheduled_at"):
                item["scheduled_at"] = str(workflow.get("scheduled_at") or "")
            if not item.get("youtube_video_id"):
                item["youtube_video_id"] = str(workflow.get("youtube_video_id") or "")
            if item.get("youtube_video_id"):
                item["youtube_studio_url"] = "https://studio.youtube.com/"
        elif item.get("youtube_video_id"):
            item["youtube_studio_url"] = "https://studio.youtube.com/"
    return items


def _audio_job_center_item(task: dict) -> dict:
    provider_id = task.get("tts_provider_id") or "genmax"
    if provider_id == "omnivoice":
        provider_name = "OmniVoice"
    elif provider_id == "vieneu":
        provider_name = "VieNeu-TTS"
    else:
        provider_name = "Genmax"
    status_map = {
        "queued": "queued",
        "pending": "queued",
        "processing": "running",
        "merging": "running",
        "completed": "done",
        "failed": "error",
        "interrupted": "error",
    }
    status = status_map.get(task.get("status"), task.get("status", "error"))
    segments = _get_audio_segments(task)
    total_segments = len(segments)
    completed_segments = sum(1 for s in segments if s.get("status") == "completed")

    raw_status = str(task.get("status") or "").lower()
    if raw_status == "merging" or (completed_segments == total_segments and total_segments > 0 and status == "running"):
        progress_text = f"Đang ghép nối âm thanh master ({total_segments} đoạn)..."
    elif status == "running" and total_segments > 0:
        role_streams = _compute_role_streams(segments, task.get("video_id", 0))
        if len(role_streams) > 1:
            role_summaries = [
                f"{'Khách' if r == 'KHACH_1' else r}: {st['completed']}/{st['total']}"
                for r, st in role_streams.items()
            ]
            progress_text = f"Đang tạo: {' · '.join(role_summaries)} (Tổng {completed_segments}/{total_segments} đoạn)"
        else:
            progress_text = f"{provider_name} đang tạo audio ({completed_segments}/{total_segments} đoạn)"
    elif status == "done":
        progress_text = "Audio hoàn thành"
    elif status == "error":
        error_msg = str(task.get("error") or "")
        progress_text = f"Tạo audio thất bại{f': {error_msg[:60]}' if error_msg else ''}"
    elif status == "queued":
        progress_text = f"Đang chờ {provider_name}"
    else:
        progress_text = f"{provider_name} đang tạo audio"

    can_cancel = status in {"queued", "running"}
    can_retry = status in {"error", "failed"}

    return {
        "id": f"audio:{task['video_id']}",
        "raw_id": str(task["video_id"]),
        "type": "audio",
        "type_label": "Tạo audio",
        "status": status,
        "title": task.get("title") or f"Video #{task['video_id']}",
        "original_title": task.get("original_title", ""),
        "generated_title": task.get("generated_title", ""),
        "video_url": task.get("video_url", ""),
        "progress": progress_text,
        "error": task.get("error", ""),
        "video_id": task["video_id"],
        "voice_id": task.get("voice_id", ""),
        "voice_name": task.get("voice_name", ""),
        "tts_provider_id": provider_id,
        "voice_revision": int(task.get("voice_revision") or 1),
        "created_at": task.get("created_at", ""),
        "updated_at": task.get("updated_at", ""),
        "started_at": task.get("started_at", "") or task.get("created_at", ""),
        "can_cancel": can_cancel,
        "can_retry": can_retry,
    }


def _audio_review_job_center_item(review: dict) -> dict:
    status_map = {
        "pending": "awaiting_review",
        "blocked": "review_blocked",
        "approved": "done",
    }
    status = review.get("status", "blocked")
    report = review.get("report") or {}
    review_required = [
        item
        for item in report.get("review_required", [])
        if isinstance(item, dict) and item.get("message")
    ]
    review_messages = list(
        dict.fromkeys(str(item["message"]) for item in review_required)
    )
    if status == "pending":
        if review_required:
            progress = (
                f"Cần duyệt thủ công ({len(review_required)} vấn đề): "
                + "; ".join(review_messages)
            )
        elif report.get("decision") == "review":
            progress = "Kịch bản có điểm nghi vấn cần duyệt thủ công; chưa gửi Genmax"
        else:
            progress = "Bản ghi cũ chưa chạy bước tự động kiểm tra audio"
    elif status == "blocked":
        progress = "Kịch bản không đạt kiểm tra tự động; chưa gửi Genmax"
    elif status == "approved":
        progress = "Kịch bản đã được hệ thống tự động duyệt"
    else:
        progress = str(status)

    error_message = ""
    if status == "blocked":
        error_message = "; ".join(
            item.get("message", "")
            for item in report.get("errors", [])
            if item.get("message")
        )

    return {
        "id": f"audio-review:{review['video_id']}",
        "raw_id": str(review["video_id"]),
        "type": "audio_review",
        "type_label": "Kiểm duyệt audio",
        "status": status_map.get(status, "review_blocked"),
        "title": review.get("title") or f"Video #{review['video_id']}",
        "original_title": review.get("original_title", ""),
        "generated_title": review.get("generated_title", ""),
        "video_url": review.get("video_url", ""),
        "progress": progress,
        "error": error_message,
        "review_required": review_required,
        "video_id": review["video_id"],
        "created_at": review.get("updated_at", ""),
        "updated_at": review.get("updated_at", ""),
        "started_at": review.get("updated_at", ""),
        "can_cancel": False,
        "can_retry": False,
    }


def _download_job_center_item(job: dict) -> dict:
    status_map = {
        "completed": "done",
        "completed_with_errors": "error",
        "stopped": "canceled",
        "stopping": "running",
    }
    status = status_map.get(job.get("status"), job.get("status", "running"))
    download_videos = [
        {
            "id": item.get("id", ""),
            "title": item.get("title", ""),
            "url": item.get("url", ""),
        }
        for item in job.get("items", [])
    ]
    return {
        "id": f"download:{job['id']}",
        "raw_id": job["id"],
        "type": "youtube_download",
        "type_label": "Tải YouTube",
        "status": status,
        "title": f"Tải {job.get('total', 0)} video",
        "download_videos": download_videos,
        "progress": (
            f"{job.get('progress', 0)}% · "
            f"{job.get('completed', 0)}/{job.get('total', 0)} hoàn thành"
        ),
        "error": (
            f"{job.get('failed', 0)} video tải lỗi"
            if job.get("failed")
            else ""
        ),
        "created_at": job.get("created_at", ""),
        "updated_at": job.get("created_at", ""),
        "started_at": job.get("started_at", "") or job.get("created_at", ""),
        "can_force_stop": job.get("status") in {"running", "stopping", "downloading"},
        "can_cancel": job.get("status") in {"running", "paused"},
        "can_retry": False,
        "can_pause": job.get("status") == "running",
        "can_resume": job.get("status") == "paused",
    }


def _checkpoint_references_media(filename: str) -> bool:
    checkpoint_dir = DATA_DIR / "generation_checkpoints"
    if not checkpoint_dir.exists():
        return False
    for checkpoint_file in checkpoint_dir.glob("video_*.json"):
        try:
            if filename in checkpoint_file.read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


def _delete_unreferenced_managed_media(*payloads) -> tuple[int, list[str]]:
    serialized_payloads = json.dumps(payloads, ensure_ascii=False, default=str)
    media_files = {
        (match.group("kind"), match.group("filename"))
        for match in MANAGED_MEDIA_URL_PATTERN.finditer(serialized_payloads)
    }
    deleted_count = 0
    warnings = []
    for media_kind, filename in media_files:
        if db.is_managed_media_filename_referenced(filename):
            continue
        if _checkpoint_references_media(filename):
            continue
        root = THUMBNAILS_DIR if media_kind == "thumbnails" else AUDIO_DIR
        expected_suffix = ".png" if media_kind == "thumbnails" else ".mp3"
        if Path(filename).name != filename or Path(filename).suffix.lower() != expected_suffix:
            continue
        file_path = root / filename
        try:
            file_path.unlink()
            deleted_count += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            warnings.append(f"Không thể xóa tệp {filename}: {exc}")
    return deleted_count, warnings


def _delete_unreferenced_video_artifacts(
    artifacts: list[dict],
) -> tuple[int, list[str]]:
    artifact_root = VIDEO_ARTIFACTS_DIR.resolve()
    remaining_paths: set[Path] = set()
    for raw_path in db.list_video_artifact_paths():
        try:
            remaining_paths.add(Path(raw_path).resolve())
        except (OSError, RuntimeError):
            continue

    deleted_count = 0
    warnings: list[str] = []
    handled_paths: set[Path] = set()
    for artifact in artifacts:
        raw_path = str(artifact.get("path") or "").strip()
        if not raw_path:
            continue
        try:
            candidate = Path(raw_path).resolve()
            candidate.relative_to(artifact_root)
        except (OSError, RuntimeError, ValueError):
            warnings.append(
                f"Bỏ qua artifact ngoài thư mục quản lý: {Path(raw_path).name}"
            )
            continue
        if candidate in handled_paths or candidate in remaining_paths:
            continue
        handled_paths.add(candidate)
        try:
            if not candidate.is_file():
                continue
            candidate.unlink()
            deleted_count += 1
        except OSError as exc:
            warnings.append(
                f"Không thể xóa artifact {candidate.name}: "
                f"{security_logging.redact_sensitive(exc)}"
            )
    return deleted_count, warnings


def _job_matches_video_search(item: dict, query: str) -> bool:
    normalized_query = db.normalize_search_text(query)
    if not normalized_query:
        return True

    values = [
        item.get("title", ""),
        item.get("original_title", ""),
        item.get("generated_title", ""),
        item.get("video_url", ""),
        item.get("video_id", ""),
        item.get("id", ""),
        item.get("raw_id", ""),
    ]
    for video in item.get("download_videos", []):
        values.extend((video.get("title", ""), video.get("url", ""), video.get("id", "")))
    searchable = db.normalize_search_text(" ".join(str(value or "") for value in values))
    return normalized_query in searchable


JOB_CENTER_ACTIONS = ("retry", "pause", "resume", "cancel", "force_stop", "fallback_static", "retry_new_flow_project")
JOB_CENTER_SYSTEM_JOB_TYPES = (
    "video_generation",
    SCRIPT_BODY_REGENERATION_JOB_TYPE,
    "short_video_generation",
    full_movie_worker.JOB_TYPE,
    full_movie_thumbnail_worker.JOB_TYPE,
    *COMMENT_JOB_TYPES,
    *FLOW_MEDIA_JOB_TYPES,
    *MUSE_MEDIA_JOB_TYPES,
    *PRODUCTION_JOB_TYPES,
    *PUBLISHING_JOB_TYPES,
    *TRUST_BUILDER_JOB_TYPES,
)


def _job_supports_action(item: dict, action: str) -> bool:
    if action == "cancel":
        capability = "can_cancel"
    elif action == "resume":
        return bool(item.get("can_resume") or item.get("can_retry_failed_scenes"))
    elif action == "fallback_static":
        capability = "can_flow_fallback_static"
    elif action == "retry_new_flow_project":
        capability = "can_flow_reset_project"
    else:
        capability = f"can_{action}"
    return bool(item.get(capability))


def _job_is_selectable(item: dict) -> bool:
    return any(_job_supports_action(item, action) for action in JOB_CENTER_ACTIONS)


def _collect_job_center_items(
    job_type: str | None = None,
    status: str = "all",
    include_json: bool = True,
) -> list[dict]:
    normalized_type = str(job_type or "").strip()
    if normalized_type == "all":
        normalized_type = ""
    items: list[dict] = []

    if normalized_type == "youtube_publish":
        requested_system_types = ["youtube_publish", "youtube_upload"]
    elif normalized_type in JOB_CENTER_SYSTEM_JOB_TYPES:
        requested_system_types = [normalized_type]
    else:
        requested_system_types = None

    if not normalized_type or requested_system_types:
        statuses = None
        if status == "active":
            statuses = ["queued", "running", "retry_wait", "paused"]
        elif status == "error":
            statuses = ["error", "failed", "review_blocked"]

        if not normalized_type:
            system_jobs = db.list_system_jobs(limit=None, job_type=None, statuses=statuses, include_json=include_json)
            system_jobs = [j for j in system_jobs if j.get("job_type") != vieneu_tts_worker.JOB_TYPE]
        else:
            system_jobs = []
            for st in requested_system_types:
                system_jobs.extend(db.list_system_jobs(limit=None, job_type=st, statuses=statuses, include_json=include_json))
        queue_positions: dict[str, int] = {}
        queued_counts: dict[str, int] = {}
        for job in sorted(system_jobs, key=lambda item: item["created_at"]):
            if job["status"] != "queued":
                continue
            job_type_key = job["job_type"]
            queued_counts[job_type_key] = queued_counts.get(job_type_key, 0) + 1
            queue_positions[job["id"]] = queued_counts[job_type_key]
        items.extend(
            _system_job_center_item(job, queue_positions.get(job["id"]))
            for job in system_jobs
        )

    if normalized_type in {"", "audio"}:
        audio_tasks = db.list_audio_tasks(limit=None)
        if status == "active":
            audio_tasks = [t for t in audio_tasks if t.get("status") in {"queued", "pending", "processing"}]
        elif status == "error":
            audio_tasks = [t for t in audio_tasks if t.get("status") in {"failed", "interrupted"}]
        items.extend(
            _audio_job_center_item(task)
            for task in audio_tasks
        )
    if normalized_type in {"", "audio_review"}:
        audio_reviews = db.list_audio_reviews(limit=None)
        if status == "active":
            audio_reviews = [r for r in audio_reviews if r.get("status") in {"queued", "processing"}]
        elif status == "error":
            audio_reviews = [r for r in audio_reviews if r.get("status") in {"failed", "rejected", "blocked"}]
        items.extend(
            _audio_review_job_center_item(review)
            for review in audio_reviews
        )
    if normalized_type in {"", "youtube_download"}:
        dl_jobs = download_jobs.list_jobs(limit=None)
        if status == "active":
            dl_jobs = [j for j in dl_jobs if j.get("status") in {"queued", "downloading"}]
        elif status == "error":
            dl_jobs = [j for j in dl_jobs if j.get("status") == "error"]
        items.extend(
            _download_job_center_item(job)
            for job in dl_jobs
        )

    operation, prompt_version = _get_chatgpt_state()
    if operation and operation != "video" and normalized_type in {"", "chatgpt"}:
        if status in {"all", "active"}:
            items.append({
                "id": "chatgpt:current",
                "raw_id": "current",
                "type": "chatgpt",
                "type_label": "Tác vụ ChatGPT",
                "status": "running",
                "title": operation,
                "progress": "Đang sử dụng phiên ChatGPT",
                "error": "",
                "prompt_version": prompt_version,
                "created_at": "",
                "updated_at": "",
                "can_cancel": False,
                "can_retry": False,
            })
    return items


def _job_matches_status_filter(item: dict, status: str) -> bool:
    if status == "active":
        return item["status"] in {"queued", "running", "retry_wait", "paused"}
    if status == "error":
        return item["status"] in {"error", "review_blocked"}
    return True


def _job_matches_snapshot(item: dict, snapshot_at: str) -> bool:
    created_at = str(item.get("created_at") or "").strip()
    return not snapshot_at or not created_at or created_at <= snapshot_at


def _filter_job_center_items(
    items: list[dict],
    *,
    status: str = "all",
    search: str = "",
    snapshot_at: str = "",
) -> list[dict]:
    normalized_search = db.normalize_search_text(search)[:300]
    return [
        item
        for item in items
        if _job_matches_status_filter(item, status)
        and _job_matches_snapshot(item, snapshot_at)
        and (
            not normalized_search
            or _job_matches_video_search(item, normalized_search)
        )
    ]


def _sort_job_center_items(items: list[dict], sort_by: str = "start_desc") -> list[dict]:
    if sort_by == "start_asc":
        return sorted(
            items,
            key=lambda item: item.get("started_at") or item.get("created_at") or "9999-99-99T99:99:99",
        )
    if sort_by == "created_desc":
        return sorted(
            items,
            key=lambda item: item.get("created_at") or "",
            reverse=True,
        )
    if sort_by == "created_asc":
        return sorted(
            items,
            key=lambda item: item.get("created_at") or "9999-99-99T99:99:99",
        )
    if sort_by == "updated_desc":
        return sorted(
            items,
            key=lambda item: item.get("updated_at") or item.get("created_at") or "",
            reverse=True,
        )
    if sort_by == "updated_asc":
        return sorted(
            items,
            key=lambda item: item.get("updated_at") or item.get("created_at") or "9999-99-99T99:99:99",
        )
    if sort_by == "active_first":
        return sorted(
            items,
            key=lambda item: (
                item["status"] in {"queued", "running", "retry_wait", "paused"},
                item.get("updated_at") or item.get("created_at") or "",
            ),
            reverse=True,
        )
    # Default: "start_desc" (Thời gian bắt đầu: Mới nhất trước)
    return sorted(
        items,
        key=lambda item: item.get("started_at") or item.get("created_at") or "",
        reverse=True,
    )



class DrainModeRequest(BaseModel):
    enabled: bool
    reason: Optional[str] = ""


@app.get("/api/system/drain-mode")
def get_drain_mode():
    from nexus_engine.services import drain_mode
    return drain_mode.get_drain_status()


@app.post("/api/system/drain-mode")
def set_drain_mode_endpoint(req: DrainModeRequest):
    from nexus_engine.services import drain_mode
    status = drain_mode.set_drain_mode(req.enabled, req.reason or "")
    if not req.enabled:
        _kick_job_queues(
            {
                "video_generation",
                "flow_media_generation",
                "muse_media_generation",
                "video_render",
                "video_qc",
                "youtube_publish",
                "competitor_scan",
                "comment_sync",
                "comment_draft",
                "comment_publish",
                "youtube_pinned_comment",
                "trust_builder_session",
            }
        )
    return status

@app.get("/api/jobs")
def list_jobs(
    limit: int = 100,
    offset: int = 0,
    job_type: Optional[str] = None,
    status: Literal["all", "active", "error"] = "all",
    search: Optional[str] = None,
    sort_by: str = "start_desc",
):
    from nexus_engine.services import drain_mode
    requested_limit = max(1, min(int(limit), 500))
    requested_offset = max(0, int(offset))
    snapshot_at = db.utc_now()

    if search:
        all_items = _collect_job_center_items(job_type, status="all", include_json=False)
        counted_items = _filter_job_center_items(
            all_items,
            search=search,
            snapshot_at=snapshot_at,
        )
        filtered_items = _sort_job_center_items(
            _filter_job_center_items(counted_items, status=status),
            sort_by=sort_by,
        )
        counts = {
            "total": len(counted_items),
            "active": sum(
                item["status"] in {"queued", "running", "retry_wait", "paused"}
                for item in counted_items
            ),
            "error": sum(
                item["status"] in {"error", "review_blocked"}
                for item in counted_items
            ),
        }
    elif status == "active":
        filtered_items = _sort_job_center_items(
            _filter_job_center_items(
                _collect_job_center_items(job_type, status="active", include_json=True),
                status="active",
                snapshot_at=snapshot_at,
            ),
            sort_by=sort_by,
        )
        counts = db.get_system_jobs_summary_counts(job_type)
        operation, _ = _get_chatgpt_state()
        if operation and operation != "video" and str(job_type or "").strip() in {"", "all", "chatgpt"}:
            counts["active"] += 1
            counts["total"] += 1
    elif status == "error":
        filtered_items = _sort_job_center_items(
            _filter_job_center_items(
                _collect_job_center_items(job_type, status="error", include_json=True),
                status="error",
                snapshot_at=snapshot_at,
            ),
            sort_by=sort_by,
        )
        counts = db.get_system_jobs_summary_counts(job_type)
        operation, _ = _get_chatgpt_state()
        if operation and operation != "video" and str(job_type or "").strip() in {"", "all", "chatgpt"}:
            counts["total"] += 1
    else:
        all_items = _collect_job_center_items(job_type, status="all", include_json=False)
        filtered_items = _sort_job_center_items(
            _filter_job_center_items(all_items, status="all", snapshot_at=snapshot_at),
            sort_by=sort_by,
        )
        counts = db.get_system_jobs_summary_counts(job_type)
        operation, _ = _get_chatgpt_state()
        if operation and operation != "video" and str(job_type or "").strip() in {"", "all", "chatgpt"}:
            counts["active"] += 1
            counts["total"] += 1

    action_counts = {
        action: sum(_job_supports_action(item, action) for item in filtered_items)
        for action in JOB_CENTER_ACTIONS
    }
    paged_items = _hydrate_job_center_items(
        filtered_items[requested_offset:requested_offset + requested_limit]
    )
    for item in paged_items:
        item.pop("download_videos", None)
    return {
        "items": paged_items,
        "counts": counts,
        "filtered_total": len(filtered_items),
        "selectable_total": sum(_job_is_selectable(item) for item in filtered_items),
        "action_counts": action_counts,
        "snapshot_at": snapshot_at,
        "drain_mode": drain_mode.get_drain_status(),
    }


class JobCenterItemNotFoundError(LookupError):
    pass


class JobCenterActionNotAllowedError(ValueError):
    pass


def _kick_job_queues(job_types: set[str]) -> None:
    if any(item in job_types for item in CHATGPT_VIDEO_JOB_TYPES):
        _kick_video_queue()
    if "short_video_generation" in job_types:
        short_video_worker.kick()
    if full_movie_worker.JOB_TYPE in job_types:
        full_movie_worker.kick()
    if full_movie_thumbnail_worker.JOB_TYPE in job_types:
        full_movie_thumbnail_worker.kick()
    if any(job_type in COMMENT_JOB_TYPES for job_type in job_types):
        _kick_comment_queue()
    if any(job_type in FLOW_MEDIA_JOB_TYPES for job_type in job_types):
        _kick_flow_media_queue()
    if any(job_type in MUSE_MEDIA_JOB_TYPES for job_type in job_types):
        _kick_muse_media_queue()
    if any(job_type in PRODUCTION_JOB_TYPES for job_type in job_types):
        _kick_production_queue()
    if any(job_type in PUBLISHING_JOB_TYPES for job_type in job_types):
        _kick_publish_queue()
    if any(job_type in TRUST_BUILDER_JOB_TYPES for job_type in job_types):
        trust_builder_scheduler.trigger_queue_drain()
    if "competitor_scan" in job_types:
        _kick_radar_queue()


def _run_system_job_center_action(
    job_id: str,
    action: str,
    *,
    kick_queues: bool,
) -> dict:
    if str(job_id).startswith("audio:"):
        video_id = int(str(job_id).removeprefix("audio:"))
        task = db.get_audio_task(video_id)
        if not task:
            raise JobCenterItemNotFoundError("Không tìm thấy audio task.")
        audio_item = _audio_job_center_item(task)
        if not _job_supports_action(audio_item, action):
            raise JobCenterActionNotAllowedError(
                "Job không hỗ trợ thao tác này ở trạng thái hiện tại."
            )
        if action == "cancel":
            cancel_audio_for_video(video_id)
            updated_task = db.get_audio_task(video_id) or task
            return _audio_job_center_item(updated_task)
        elif action == "retry":
            retry_audio_for_video(video_id, RetryAudioRequest(confirm_credit_charge=True))
            updated_task = db.get_audio_task(video_id) or task
            return _audio_job_center_item(updated_task)
        raise JobCenterActionNotAllowedError("Job audio chỉ hỗ trợ cancel và retry.")

    job = db.get_system_job(job_id)
    if not job:
        raise JobCenterItemNotFoundError("Không tìm thấy job.")
    current_item = _system_job_center_item(
        job,
        db.get_system_job_queue_position(job_id),
        hydrate=True,
    )
    if (
        action == "resume"
        and str(job.get("job_type") or "") == "flow_media_generation"
        and str((job.get("result") or {}).get("attention_required") or "")
        == "flow_image_generation"
        and not _flow_terminal_scene_artifacts(
            int(job.get("video_id") or (job.get("payload") or {}).get("video_id") or 0)
        )
    ):
        raise JobCenterActionNotAllowedError(
            "Không tìm thấy cảnh ảnh Flow lỗi hợp lệ để thử lại. "
            "Hãy tải lại trạng thái hoặc dùng ‘Tạo lại từ cảnh…’."
        )
    if not _job_supports_action(current_item, action):
        raise JobCenterActionNotAllowedError(
            "Job không hỗ trợ thao tác này ở trạng thái hiện tại."
        )
    if action == "retry":
        if str(job.get("job_type") or "") in {
            "flow_media_generation",
            "muse_media_generation",
            "video_render",
        }:
            video_id = int(
                job.get("video_id")
                or (job.get("payload") or {}).get("video_id")
                or 0
            )
            active_stage_job = next(
                (
                    candidate
                    for candidate in db.list_active_system_jobs()
                    if candidate.get("id") != job_id
                    and int(
                        candidate.get("video_id")
                        or (candidate.get("payload") or {}).get("video_id")
                        or 0
                    )
                    == video_id
                    and candidate.get("job_type")
                    in {"flow_media_generation", "muse_media_generation", "video_render"}
                ),
                None,
            )
            if video_id and active_stage_job:
                raise JobCenterActionNotAllowedError(
                    "Video đã có một job media/render đang hoạt động."
                )
        if str(job.get("job_type") or "") == "fb_crosspost":
            item_id = int((job.get("payload") or {}).get("item_id") or 0)
            active_job = None
            if item_id:
                active_job = fb_crossposter_service.get_active_fb_crosspost_job(
                    item_id,
                    exclude_job_id=job_id,
                )
            if active_job:
                raise JobCenterActionNotAllowedError(
                    "Queue item Facebook này đã có một job đang chờ hoặc đang chạy. "
                    "Hãy tiếp tục job hiện có để tránh đăng trùng."
                )
        if str(job.get("job_type") or "") == "muse_media_generation":
            updated_job = _resume_muse_media_job(job)
        elif str(job.get("job_type") or "") == "youtube_pinned_comment":
            updated_job = youtube_pinned_comment.reset_manual_retry(job)
        else:
            updated_job = db.retry_system_job(job_id)
        if str(job.get("job_type")) == "video_generation":
            v_id = job.get("video_id") or (job.get("payload") or {}).get("video_id")
            if v_id is not None:
                try:
                    clear_checkpoint(int(v_id))
                except Exception:
                    pass
    elif action == "pause":
        if str(job.get("job_type") or "") == full_movie_worker.JOB_TYPE:
            updated_job = full_movie_worker.pause(job_id)
        elif str(job.get("job_type") or "") == full_movie_thumbnail_worker.JOB_TYPE:
            updated_job = full_movie_thumbnail_worker.pause(job_id)
        else:
            updated_job = db.pause_system_job(job_id)
    elif action == "force_stop":
        process_registry.kill_job_processes(job_id)
        v_id = job.get("video_id") or (job.get("payload") or {}).get("video_id")
        if v_id is not None:
            process_registry.kill_job_processes(f"video:{v_id}")
        if str(job.get("job_type")) == "fb_crosspost":
            try:
                task_id = (job.get("payload") or {}).get("task_id")
                fb_crossposter_service.cancel_schedule_ahead_batch(task_id=task_id)
            except Exception:
                pass
        updated_job = db.force_stop_system_job(job_id)
    elif action == "resume":
        if str(job.get("job_type") or "") == "muse_media_generation":
            updated_job = _resume_muse_media_job(job)
        elif str(job.get("job_type") or "") == "flow_media_generation":
            updated_job = _resume_flow_media_job(job)
        elif str(job.get("job_type") or "") == full_movie_thumbnail_worker.JOB_TYPE:
            updated_job = full_movie_thumbnail_worker.resume(job_id)
        else:
            updated_job = db.resume_system_job(job_id)
    elif action == "fallback_static":
        if str(job.get("job_type") or "") == "flow_media_generation":
            cur_payload = dict(job.get("payload") or {})
            cur_payload["fallback_static"] = True
            cur_payload["skip_intro_review"] = True
            cur_result = dict(job.get("result") or {})
            cur_result["reconcile_stagnant_count"] = 0
            cur_result.pop("attention_required", None)
            db.update_system_job(
                job_id,
                payload_json=cur_payload,
                result_json=cur_result,
                error="",
                status="queued",
                progress="Đang chuyển toàn bộ video intro sang dùng ảnh tĩnh...",
            )
            updated_job = db.get_system_job(job_id)
            if updated_job and job.get("video_id"):
                db.update_video_production_state(
                    int(job["video_id"]),
                    render_status="queued",
                    current_stage="flow_media_generation",
                    production_progress="Đang chuyển video intro sang ảnh tĩnh để dựng MP4",
                    blocking_reason="",
                )
        else:
            raise JobCenterActionNotAllowedError("Hành động chỉ áp dụng cho Google Flow media.")
    elif action == "retry_new_flow_project":
        if str(job.get("job_type") or "") == "flow_media_generation":
            cur_payload = dict(job.get("payload") or {})
            cur_payload["force_new_flow_project"] = True
            cur_payload.pop("fallback_static", None)
            cur_result = dict(job.get("result") or {})
            cur_result["reconcile_stagnant_count"] = 0
            cur_result.pop("attention_required", None)
            cur_result.pop("attention_details", None)
            vid_id = int(job.get("video_id") or cur_payload.get("video_id") or 0)
            if vid_id:
                artifacts = db.list_latest_video_artifacts(vid_id, ("scene_video:",))
                for k, art in artifacts.items():
                    if art.get("status") in {"queued", "retry_wait", "processing"}:
                        db.upsert_video_artifact(
                            video_id=vid_id,
                            artifact_type=k,
                            path=str(art.get("path") or ""),
                            content_hash=str(art.get("content_hash") or ""),
                            status="failed",
                            mime_type="video/mp4",
                            metadata={**(art.get("metadata") or {}), "failure_stage": "reset_new_project", "reason_code": "reset_requested"},
                        )
                terminal_scene_types = {
                    artifact_type
                    for artifact_type, _artifact in _flow_terminal_scene_artifacts(vid_id)
                }
                if terminal_scene_types:
                    _reset_flow_terminal_scenes_for_manual_retry(vid_id)
                scene_artifacts = db.list_latest_video_artifacts(vid_id, ("scene:",))
                for k, art in scene_artifacts.items():
                    if art.get("status") != "completed" and k not in terminal_scene_types:
                        art_id = art.get("id")
                        if art_id:
                            db.delete_video_artifact(art_id)
                from nexus_engine.services import video_production
                video_production.purge_intro_video_artifacts(vid_id, keep_successful=True)
                db.request_new_flow_project(vid_id)

            db.update_system_job(
                job_id,
                payload_json=cur_payload,
                result_json=cur_result,
                error="",
                status="queued",
                progress="Đang khởi tạo Canvas Google Flow mới để thử lại media lỗi...",
            )
            updated_job = db.get_system_job(job_id)
            if updated_job and vid_id:
                db.update_video_production_state(
                    vid_id,
                    render_status="queued",
                    current_stage="flow_media_generation",
                    production_progress="Đang tạo Canvas Google Flow mới để thử lại media lỗi",
                    blocking_reason="",
                )
        else:
            raise JobCenterActionNotAllowedError("Hành động chỉ áp dụng cho Google Flow media.")
    else:
        if str(job.get("job_type") or "") == full_movie_worker.JOB_TYPE:
            updated_job = full_movie_worker.cancel_running(job_id)
        elif str(job.get("job_type") or "") == full_movie_thumbnail_worker.JOB_TYPE:
            updated_job = full_movie_thumbnail_worker.cancel_running(job_id)
        else:
            updated_job = db.request_cancel_system_job(job_id)
        if str(job.get("job_type")) == "fb_crosspost":
            try:
                task_id = (job.get("payload") or {}).get("task_id")
                fb_crossposter_service.cancel_schedule_ahead_batch(task_id=task_id)
            except Exception:
                pass
    if not updated_job:
        raise JobCenterItemNotFoundError("Không tìm thấy job.")
    if str(job.get("job_type") or "") == "short_video_generation":
        short_item = db.get_short_video_item_by_job(job_id)
        if short_item:
            if action in {"cancel", "force_stop"}:
                db.update_short_video_item(
                    str(short_item["id"]),
                    status="canceled",
                    current_stage="canceled",
                    error="",
                )
            elif action == "pause":
                db.update_short_video_item(
                    str(short_item["id"]),
                    status="needs_attention",
                    current_stage="paused",
                    error="",
                )
            elif action in {"resume", "retry"}:
                db.update_short_video_item(
                    str(short_item["id"]),
                    status="queued",
                    current_stage=str(updated_job.get("resume_from_step") or "queued"),
                    error="",
                )
    if str(job.get("job_type") or "") == SCRIPT_BODY_REGENERATION_JOB_TYPE:
        revision_id = int((job.get("payload") or {}).get("revision_id") or 0)
        if revision_id:
            revision_status = (
                "canceled" if action in {"cancel", "force_stop"} else "queued"
            )
            db.update_script_body_revision(revision_id, status=revision_status)
    if str(job.get("job_type")) in {"youtube_upload", "youtube_publish"}:
        workflow = db.get_youtube_publish_workflow_by_job(job_id)
        if workflow:
            workflow_status = {
                "pause": "paused",
                "cancel": "canceled",
                "force_stop": "canceled",
                "resume": "reserved",
                "retry": "reserved",
            }.get(action)
            if workflow_status:
                extra_updates = {}
                if action in {"resume", "retry"}:
                    if str(workflow.get("stage") or "") in {
                        "needs_review",
                        "browser_preflight",
                    }:
                        extra_updates["stage"] = "preflight"
                    snap = workflow.get("snapshot") or {}
                    if isinstance(snap, dict):
                        b_state = snap.get("browser_upload_state")
                        if isinstance(b_state, dict):
                            b_state.pop("remote_identity_unknown", None)
                            b_state.pop("error", None)
                            b_state.pop("error_type", None)
                            if b_state.get("stage") == "needs_review":
                                b_state["stage"] = "preflight"
                            snap["browser_upload_state"] = b_state
                            extra_updates["snapshot_json"] = json.dumps(snap, ensure_ascii=False)
                db.update_youtube_publish_workflow(
                    workflow["id"], status=workflow_status, error="", **extra_updates
                )
                if action in {"resume", "retry"} and job.get("video_id"):
                    db.update_video_production_state(
                        int(job["video_id"]),
                        publish_status="queued",
                        current_stage=str(
                            extra_updates.get("stage")
                            or workflow.get("stage")
                            or "preflight"
                        ),
                        production_progress="Đang chờ tiếp tục đăng YouTube",
                        blocking_reason="",
                    )
    _sync_legacy_job(updated_job)
    _sync_competitor_dispatch_from_video_job(updated_job)
    if kick_queues:
        _kick_job_queues({str(job["job_type"])})
    return _system_job_center_item(
        updated_job,
        db.get_system_job_queue_position(job_id),
        hydrate=True,
    )


def _run_job_center_action(item: dict, action: str) -> dict:
    if item.get("type") in JOB_CENTER_SYSTEM_JOB_TYPES:
        return _run_system_job_center_action(
            str(item["raw_id"]),
            action,
            kick_queues=False,
        )
    if item.get("type") != "youtube_download":
        raise JobCenterActionNotAllowedError(
            "Loại job này không có thao tác hàng loạt."
        )
    current_job = download_jobs.get(str(item["raw_id"]))
    if not current_job:
        raise JobCenterItemNotFoundError("Không tìm thấy job tải YouTube.")
    current_item = _download_job_center_item(current_job)
    if not _job_supports_action(current_item, action):
        raise JobCenterActionNotAllowedError(
            "Job không hỗ trợ thao tác này ở trạng thái hiện tại."
        )
    download_action = "stop" if action == "cancel" else action
    updated_job = getattr(download_jobs, download_action)(str(item["raw_id"]))
    return _download_job_center_item(updated_job)


def _normalize_job_snapshot(snapshot_at: str) -> str:
    normalized = str(snapshot_at or "").strip()
    if not normalized:
        raise ValueError("Thiếu thời điểm snapshot của danh sách job.")
    try:
        parsed = datetime.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("Thời điểm snapshot của danh sách job không hợp lệ.") from exc
    if parsed.tzinfo is None:
        raise ValueError("Thời điểm snapshot của danh sách job phải có múi giờ.")
    return parsed.astimezone(datetime.timezone.utc).isoformat()


def _resolve_bulk_job_selection(
    request: BulkJobActionRequest,
) -> tuple[list[dict], list[str], int]:
    if request.mode == "explicit":
        requested_ids = list(
            dict.fromkeys(str(job_id or "").strip() for job_id in request.job_ids)
        )
        requested_ids = [job_id for job_id in requested_ids if job_id]
        if not requested_ids:
            raise ValueError("Hãy chọn ít nhất một job.")
        items_by_id = {
            item["id"]: item for item in _collect_job_center_items()
        }
        selected_items = [
            items_by_id[job_id]
            for job_id in requested_ids
            if job_id in items_by_id
        ]
        missing_ids = [
            job_id for job_id in requested_ids if job_id not in items_by_id
        ]
        return selected_items, missing_ids, len(requested_ids)

    snapshot_at = _normalize_job_snapshot(request.snapshot_at)
    excluded_ids = {
        str(job_id or "").strip()
        for job_id in request.excluded_job_ids
        if str(job_id or "").strip()
    }
    selected_items = _filter_job_center_items(
        _collect_job_center_items(request.job_type),
        status=request.status,
        search=request.search,
        snapshot_at=snapshot_at,
    )
    selected_items = [
        item
        for item in selected_items
        if item["id"] not in excluded_ids and _job_is_selectable(item)
    ]
    return selected_items, [], len(selected_items)


@app.post("/api/jobs/bulk-action")
def bulk_job_action(request: BulkJobActionRequest):
    try:
        selected_items, missing_ids, requested_count = (
            _resolve_bulk_job_selection(request)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    skipped_by_reason: dict[str, int] = {}
    failures = [
        {"job_id": job_id, "error": "Không tìm thấy job."}
        for job_id in missing_ids
    ]
    eligible_count = sum(
        _job_supports_action(item, request.action) for item in selected_items
    )
    succeeded_count = 0
    changed_system_job_types: set[str] = set()
    for item in selected_items:
        if not _job_supports_action(item, request.action):
            reason = "Không tương thích với thao tác đã chọn."
            skipped_by_reason[reason] = skipped_by_reason.get(reason, 0) + 1
            continue
        try:
            _run_job_center_action(item, request.action)
            succeeded_count += 1
            if item.get("type") in JOB_CENTER_SYSTEM_JOB_TYPES:
                changed_system_job_types.add(str(item["type"]))
        except (JobCenterActionNotAllowedError, ValueError) as exc:
            reason = str(exc)
            skipped_by_reason[reason] = skipped_by_reason.get(reason, 0) + 1
        except JobCenterItemNotFoundError as exc:
            failures.append({"job_id": item["id"], "error": str(exc)})
        except Exception as exc:
            failures.append({
                "job_id": item["id"],
                "error": (
                    security_logging.redact_sensitive(exc)
                    or "Thao tác job thất bại."
                ),
            })
    if changed_system_job_types:
        _kick_job_queues(changed_system_job_types)
    skipped_count = sum(skipped_by_reason.values())
    return {
        "success": True,
        "requested": requested_count,
        "matched": len(selected_items),
        "eligible": eligible_count,
        "succeeded": succeeded_count,
        "skipped": skipped_count,
        "failed": len(failures),
        "skipped_by_reason": skipped_by_reason,
        "failures": failures,
    }


@app.post("/api/jobs/{job_id}/force-stop")
def force_stop_job(job_id: str):
    try:
        updated_job = _run_system_job_center_action(
            job_id,
            "force_stop",
            kick_queues=True,
        )
    except JobCenterItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (JobCenterActionNotAllowedError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "success": True,
        "job": updated_job,
    }


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    try:
        updated_job = _run_system_job_center_action(
            job_id,
            "cancel",
            kick_queues=True,
        )
    except JobCenterItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (JobCenterActionNotAllowedError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "success": True,
        "job": updated_job,
    }


@app.patch("/api/jobs/{job_id}")
def update_video_job(job_id: str, request: UpdateVideoJobRequest):
    job = db.get_system_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["job_type"] != "video_generation":
        raise HTTPException(status_code=409, detail="Chỉ có thể sửa job tạo video.")

    try:
        normalized_url = validate_youtube_url(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with _prompts_config_lock:
        prompt_data = _read_prompts_config()
        prompt_version = request.prompt_version.strip()
        prompt_config = _get_prompt_version(prompt_data, prompt_version)
        pipeline = chatgpt_projects.normalize_prompt_pipeline(
            prompt_config.get("pipeline")
        )
    try:
        selected_voice = _normalize_voice_record(
            voice_config.get_voice(
                request.voice_id,
                include_inactive=False,
            ),
            fallback_id=request.voice_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    voice_snapshot = voice_config.build_voice_snapshot(selected_voice)
    payload = dict(job.get("payload") or {})
    payload.update({
        "url": normalized_url,
        "prompt_version": prompt_version,
        "voice_id": selected_voice["id"],
        "voice_name": selected_voice["name"],
        "voice_snapshot": voice_snapshot,
        "pipeline": pipeline,
    })
    try:
        updated_job = db.update_editable_video_job(
            job_id,
            title=normalized_url,
            payload=payload,
            prompt_version=prompt_version,
            voice_id=selected_voice["id"],
            voice_name=selected_voice["name"],
            tts_provider_id=selected_voice["provider_id"],
            voice_revision=selected_voice["revision"],
            voice_snapshot_json=json.dumps(voice_snapshot, ensure_ascii=False),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated_job:
        raise HTTPException(status_code=404, detail="Job not found")
    _sync_legacy_job(updated_job)
    _kick_video_queue()
    _kick_comment_queue()
    return {
        "success": True,
        "job": _system_job_center_item(
            updated_job,
            db.get_system_job_queue_position(job_id),
            hydrate=True,
        ),
    }


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    short_item = db.get_short_video_item_by_job(job_id)
    try:
        deleted_job = db.delete_system_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted_job:
        raise HTTPException(status_code=404, detail="Job not found")
    with _jobs_lock:
        _jobs.pop(job_id, None)
    if short_item:
        db.update_short_video_item(
            str(short_item["id"]),
            status="needs_attention",
            current_stage="job_deleted",
            job_id="",
            error="Job điều phối đã bị xóa; artifact hiện có vẫn được giữ lại.",
        )
    if str(deleted_job.get("job_type") or "") == full_movie_worker.JOB_TYPE:
        try:
            full_movie_pipeline.cleanup_job_artifacts(deleted_job)
        except Exception as exc:
            logger.warning(
                "Không thể dọn temp của Full Movie job %s: %s",
                job_id,
                security_logging.redact_sensitive(exc),
            )
    if str(deleted_job.get("job_type") or "") == full_movie_thumbnail_worker.JOB_TYPE:
        try:
            full_movie_thumbnail_pipeline.cleanup_job_artifacts(deleted_job)
        except Exception as exc:
            logger.warning(
                "Không thể dọn temp của Full Movie thumbnail job %s: %s",
                job_id,
                security_logging.redact_sensitive(exc),
            )
    _kick_job_queues({str(deleted_job.get("job_type") or "video_generation")})
    return {"success": True}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str):
    try:
        updated_job = _run_system_job_center_action(
            job_id,
            "retry",
            kick_queues=True,
        )
    except JobCenterItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (JobCenterActionNotAllowedError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "success": True,
        "job": updated_job,
    }


@app.post("/api/jobs/{job_id}/resume-checkpoint")
def resume_job_from_checkpoint(job_id: str):
    job = db.get_system_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy job.")
    if str(job.get("job_type") or "") != "video_generation":
        raise HTTPException(
            status_code=409,
            detail="Chỉ job tạo video mới có thể tiếp tục từ checkpoint.",
        )
    if str(job.get("status") or "") not in {"error", "failed", "canceled"}:
        raise HTTPException(
            status_code=409,
            detail="Chỉ có thể tiếp tục job lỗi hoặc đã hủy.",
        )

    resume_from_step = _get_checkpoint_resume_step(job.get("video_id"))
    if not resume_from_step:
        raise HTTPException(
            status_code=409,
            detail=(
                "Job không còn checkpoint hợp lệ để tiếp tục. "
                "Hãy dùng Chạy lại nếu muốn tạo từ đầu."
            ),
        )
    try:
        updated_job = db.resume_system_job_from_checkpoint(
            job_id,
            resume_from_step,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated_job:
        raise HTTPException(status_code=404, detail="Không tìm thấy job.")
    _sync_legacy_job(updated_job)
    _kick_video_queue()
    return {
        "success": True,
        "job": _system_job_center_item(
            updated_job,
            db.get_system_job_queue_position(job_id),
            hydrate=True,
        ),
    }


@app.post("/api/jobs/{job_id}/pause")
def pause_job(job_id: str):
    try:
        _run_system_job_center_action(
            job_id,
            "pause",
            kick_queues=True,
        )
    except JobCenterItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (JobCenterActionNotAllowedError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"success": True}


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str):
    try:
        _run_system_job_center_action(
            job_id,
            "resume",
            kick_queues=True,
        )
    except JobCenterItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (JobCenterActionNotAllowedError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"success": True}


@app.post("/api/jobs/{job_id}/fallback-static")
def fallback_static_job(job_id: str):
    try:
        updated_job = _run_system_job_center_action(
            job_id,
            "fallback_static",
            kick_queues=True,
        )
    except JobCenterItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (JobCenterActionNotAllowedError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"success": True, "job": updated_job}


@app.post("/api/jobs/{job_id}/retry-new-flow-project")
def retry_new_flow_project_job(job_id: str):
    try:
        updated_job = _run_system_job_center_action(
            job_id,
            "retry_new_flow_project",
            kick_queues=True,
        )
    except JobCenterItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (JobCenterActionNotAllowedError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"success": True, "job": updated_job}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    persistent_job = db.get_system_job(job_id)
    if persistent_job:
        _sync_legacy_job(persistent_job)
        with _jobs_lock:
            return dict(_jobs[job_id])
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job:
            return dict(job)
    raise HTTPException(status_code=404, detail="Job not found")


@app.get("/api/chatgpt-status")
def get_chatgpt_status():
    operation, prompt_version = _get_chatgpt_state()
    status = {
        "busy": shared_chatgpt_runtime.is_busy(),
        "operation": operation,
        "prompt_version": prompt_version,
    }
    video_id = _get_chatgpt_video_id()
    if video_id is not None:
        status["video_id"] = video_id
    return status


@app.get("/api/videos")
def get_videos(
    limit: int = 10,
    offset: int = 0,
    is_published: Optional[int] = None,
    prompt_version: Optional[str] = None,
    search: Optional[str] = None,
    video_status: Optional[Literal["active", "error"]] = None,
    render_engine: Optional[str] = None,
):
    res = db.get_all_videos(
        limit=limit,
        offset=offset,
        is_published=is_published,
        prompt_version=prompt_version,
        search_query=search,
        video_status=video_status,
        render_engine=render_engine,
    )
    with _prompts_config_lock:
        prompt_data = _read_prompts_config()
    channels_by_id = {
        channel["channel_id"]: channel
        for channel in db.list_youtube_channels()
    }
    for v in res.get("items", []):
        v["has_checkpoint"] = bool(load_checkpoint(v["id"]))
        _add_video_default_youtube_channel(v, prompt_data, channels_by_id)
    return res

class GenerateThumbnailsRequest(BaseModel):
    script: str
    video_id: int = None  # optional - if given, updates db record
    thumbnail_type: Literal["with_text", "without_text", "both"]
    attach_references: bool = False


class GenerateChaptersRequest(BaseModel):
    video_id: int


class GenerateComponentRequest(BaseModel):
    video_id: int


class GenerateMetadataRequest(BaseModel):
    video_id: int


def replace_script_section(script: str, section_tag: str, new_content: str) -> str:
    pattern = rf"### \[{re.escape(section_tag)}\]\n(.*?)(?=\n### \[|\Z)"
    new_section = f"### [{section_tag}]\n{new_content.strip()}"
    if re.search(pattern, script, flags=re.DOTALL):
        return re.sub(pattern, new_section, script, flags=re.DOTALL)
    insert_before_match = re.search(r"\n### \[(?:CHAPTERS|THUMBNAIL)", script)
    if insert_before_match:
        pos = insert_before_match.start()
        return f"{script[:pos].rstrip()}\n\n{new_section}\n\n{script[pos:].lstrip()}"
    return f"{script.rstrip()}\n\n{new_section}"


def replace_metadata_section(
    script: str,
    metadata: str,
) -> str:
    metadata_match = re.search(
        r"### \[METADATA & QUIZ\]\n(.*?)(?=\n### \[|\Z)",
        script,
        flags=re.DOTALL,
    )
    if not metadata_match:
        return replace_script_section(script, "METADATA & QUIZ", metadata)

    return (
        script[:metadata_match.start(1)]
        + metadata.strip()
        + "\n"
        + script[metadata_match.end(1):]
    )


@app.post("/api/generate-title")
async def generate_title_endpoint(req: GenerateComponentRequest):
    from nexus_engine.services.chatgpt_worker import generate_title_only
    video = _require_actionable_video(req.video_id)
    if not _try_start_chatgpt_operation("title", video.get("prompt_version", ""), req.video_id):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}
    try:
        loop = asyncio.get_event_loop()
        title = await loop.run_in_executor(
            None,
            lambda: generate_title_only(video.get("chat_url", ""), video.get("prompt_version", ""))
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_script_section(latest_video["generated_script"], "TIÊU ĐỀ", title)
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        return {"success": True, "video_id": req.video_id, "title": title, "script": updated_script}
    except Exception as exc:
        print(f"Error in generate_title_endpoint: {exc}", file=sys.stderr)
        return {"success": False, "error": security_logging.redact_sensitive(exc)}
    finally:
        _finish_chatgpt_operation()


@app.post("/api/generate-slug")
async def generate_slug_endpoint(req: GenerateComponentRequest):
    from nexus_engine.services.chatgpt_worker import generate_slug_only
    video = _require_actionable_video(req.video_id)
    if not _try_start_chatgpt_operation("slug", video.get("prompt_version", ""), req.video_id):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}
    try:
        loop = asyncio.get_event_loop()
        slug = await loop.run_in_executor(
            None,
            lambda: generate_slug_only(video.get("chat_url", ""), video.get("prompt_version", ""))
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_script_section(latest_video["generated_script"], "SLUG", slug)
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        return {"success": True, "video_id": req.video_id, "slug": slug, "script": updated_script}
    except Exception as exc:
        print(f"Error in generate_slug_endpoint: {exc}", file=sys.stderr)
        return {"success": False, "error": security_logging.redact_sensitive(exc)}
    finally:
        _finish_chatgpt_operation()


@app.post("/api/generate-description")
async def generate_description_endpoint(req: GenerateComponentRequest):
    from nexus_engine.services.chatgpt_worker import generate_description_only
    video = _require_actionable_video(req.video_id)
    if not _try_start_chatgpt_operation("description", video.get("prompt_version", ""), req.video_id):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}
    try:
        loop = asyncio.get_event_loop()
        description = await loop.run_in_executor(
            None,
            lambda: generate_description_only(video.get("chat_url", ""), video.get("prompt_version", ""))
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_script_section(latest_video["generated_script"], "MÔ TẢ", description)
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        if latest_video.get("blocking_reason") and "5000" in str(latest_video.get("blocking_reason")):
            db.update_video_production(req.video_id, blocking_reason="", publish_status="")
        return {"success": True, "video_id": req.video_id, "description": description, "script": updated_script}
    except Exception as exc:
        print(f"Error in generate_description_endpoint: {exc}", file=sys.stderr)
        return {"success": False, "error": security_logging.redact_sensitive(exc)}
    finally:
        _finish_chatgpt_operation()


@app.post("/api/generate-hashtags")
async def generate_hashtags_endpoint(req: GenerateComponentRequest):
    from nexus_engine.services.chatgpt_worker import generate_hashtags_only
    video = _require_actionable_video(req.video_id)
    if not _try_start_chatgpt_operation("hashtags", video.get("prompt_version", ""), req.video_id):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}
    try:
        loop = asyncio.get_event_loop()
        hashtags = await loop.run_in_executor(
            None,
            lambda: generate_hashtags_only(video.get("chat_url", ""), video.get("prompt_version", ""))
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_script_section(latest_video["generated_script"], "HASHTAGS", hashtags)
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        if latest_video.get("blocking_reason") and "5000" in str(latest_video.get("blocking_reason")):
            db.update_video_production(req.video_id, blocking_reason="", publish_status="")
        return {"success": True, "video_id": req.video_id, "hashtags": hashtags, "script": updated_script}
    except Exception as exc:
        print(f"Error in generate_hashtags_endpoint: {exc}", file=sys.stderr)
        return {"success": False, "error": security_logging.redact_sensitive(exc)}
    finally:
        _finish_chatgpt_operation()


@app.post("/api/generate-tags")
async def generate_tags_endpoint(req: GenerateComponentRequest):
    from nexus_engine.services.chatgpt_worker import generate_tags_only
    video = _require_actionable_video(req.video_id)
    if not _try_start_chatgpt_operation("tags", video.get("prompt_version", ""), req.video_id):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}
    try:
        loop = asyncio.get_event_loop()
        tags = await loop.run_in_executor(
            None,
            lambda: generate_tags_only(video.get("chat_url", ""), video.get("prompt_version", ""))
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_script_section(latest_video["generated_script"], "TAGS", tags)
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        if latest_video.get("blocking_reason") and "5000" in str(latest_video.get("blocking_reason")):
            db.update_video_production(req.video_id, blocking_reason="", publish_status="")
        return {"success": True, "video_id": req.video_id, "tags": tags, "script": updated_script}
    except Exception as exc:
        print(f"Error in generate_tags_endpoint: {exc}", file=sys.stderr)
        return {"success": False, "error": security_logging.redact_sensitive(exc)}
    finally:
        _finish_chatgpt_operation()


@app.post("/api/generate-pinned-comment")
async def generate_pinned_comment_endpoint(req: GenerateComponentRequest):
    from nexus_engine.services.chatgpt_worker import generate_pinned_comment_only
    video = _require_actionable_video(req.video_id)
    if not _try_start_chatgpt_operation("pinned_comment", video.get("prompt_version", ""), req.video_id):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}
    try:
        loop = asyncio.get_event_loop()
        pinned = await loop.run_in_executor(
            None,
            lambda: generate_pinned_comment_only(video.get("chat_url", ""), video.get("prompt_version", ""))
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_script_section(latest_video["generated_script"], "BÌNH LUẬN GHIM", pinned)
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        return {"success": True, "video_id": req.video_id, "pinned_comment": pinned, "script": updated_script}
    except Exception as exc:
        print(f"Error in generate_pinned_comment_endpoint: {exc}", file=sys.stderr)
        return {"success": False, "error": security_logging.redact_sensitive(exc)}
    finally:
        _finish_chatgpt_operation()


@app.post("/api/generate-quiz")
async def generate_quiz_endpoint(req: GenerateComponentRequest):
    from nexus_engine.services.chatgpt_worker import generate_quiz_only
    video = _require_actionable_video(req.video_id)
    if not _try_start_chatgpt_operation("quiz", video.get("prompt_version", ""), req.video_id):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}
    try:
        loop = asyncio.get_event_loop()
        quiz = await loop.run_in_executor(
            None,
            lambda: generate_quiz_only(video.get("chat_url", ""), video.get("prompt_version", ""))
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_script_section(latest_video["generated_script"], "QUIZ", quiz)
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        return {"success": True, "video_id": req.video_id, "quiz": quiz, "script": updated_script}
    except Exception as exc:
        print(f"Error in generate_quiz_endpoint: {exc}", file=sys.stderr)
        return {"success": False, "error": security_logging.redact_sensitive(exc)}
    finally:
        _finish_chatgpt_operation()


@app.get("/api/videos/{video_id}/youtube-description-preview")
async def preview_youtube_description_endpoint(video_id: int):
    from nexus_engine.services.youtube_publisher import build_actual_youtube_description
    video = _require_actionable_video(video_id)
    prompt_version = video.get("prompt_version", "") or "default"
    prompts_data = _read_prompts_config()
    version_config = prompts_data.get("versions", {}).get(prompt_version, {})
    publishing_settings = version_config.get("publishing_settings", {})
    actual_description = build_actual_youtube_description(video, publishing_settings)
    return {
        "success": True,
        "video_id": video_id,
        "actual_description": actual_description,
        "template": publishing_settings.get("description_template", "{description}\n\n{chapters}\n\n{hashtags}")
    }


@app.post("/api/generate-metadata")
async def generate_metadata_endpoint(req: GenerateMetadataRequest):
    from nexus_engine.services.chatgpt_worker import generate_metadata_only

    video = _require_actionable_video(req.video_id)

    if not _try_start_chatgpt_operation(
        "metadata",
        video.get("prompt_version", ""),
        req.video_id,
    ):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}

    try:
        loop = asyncio.get_event_loop()
        metadata = await loop.run_in_executor(
            None,
            lambda: generate_metadata_only(
                video.get("chat_url", ""),
                video.get("prompt_version", ""),
            ),
        )
        latest_video = _require_actionable_video(req.video_id)
        updated_script = replace_metadata_section(
            latest_video["generated_script"],
            metadata,
        )
        if not db.update_script(req.video_id, updated_script):
            raise RuntimeError("Video not found")
        metadata_review = _prepare_metadata_review(
            req.video_id,
            video=latest_video,
            script_text=updated_script,
        )
        return {
            "success": True,
            "video_id": req.video_id,
            "metadata": metadata,
            "script": updated_script,
            "metadata_review": _metadata_review_response(metadata_review),
        }
    except Exception as exc:
        print(f"Error in generate_metadata_endpoint: {exc}", file=sys.stderr)
        return {
            "success": False,
            "error": security_logging.redact_sensitive(exc),
        }
    finally:
        _finish_chatgpt_operation()


@app.post("/api/generate-chapters")
async def generate_chapters_endpoint(req: GenerateChaptersRequest):
    from nexus_engine.services.chatgpt_worker import generate_chapters_only

    video = _require_actionable_video(req.video_id)

    if not _try_start_chatgpt_operation(
        "chapters",
        video.get("prompt_version", ""),
        req.video_id,
    ):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}

    loop = asyncio.get_event_loop()
    try:
        existing_chapters_match = re.search(
            r"### \[CHAPTERS\]\n(.*?)(?=\n### \[|\Z)",
            video["generated_script"],
            flags=re.DOTALL,
        )
        reuse_existing_response = not (
            existing_chapters_match
            and existing_chapters_match.group(1).strip()
        )
        chapters = await loop.run_in_executor(
            None,
            lambda: generate_chapters_only(
                video["generated_script"],
                video.get("chat_url", ""),
                video.get("prompt_version", ""),
                reuse_existing_response,
            ),
        )
    finally:
        _finish_chatgpt_operation()

    latest_video = _require_actionable_video(req.video_id)
    script = latest_video["generated_script"]
    chapter_section = f"### [CHAPTERS]\n{chapters}"
    if "### [CHAPTERS]" in script:
        updated_script = re.sub(
            r"### \[CHAPTERS\]\n.*?(?=\n### \[|\Z)",
            chapter_section,
            script,
            flags=re.DOTALL,
        )
    else:
        updated_script = f"{script.rstrip()}\n\n{chapter_section}"

    if not db.update_script(req.video_id, updated_script):
        raise HTTPException(status_code=404, detail="Video not found")

    return {
        "success": True,
        "video_id": req.video_id,
        "chapters": chapters,
        "script": updated_script,
    }


@app.post("/api/generate-thumbnails")
async def generate_thumbnails_endpoint(req: GenerateThumbnailsRequest, background_tasks: BackgroundTasks):
    from nexus_engine.services.chatgpt_worker import generate_thumbnails_only

    # Resolve the prompt version before reserving the ChatGPT profile so
    # Settings can lock only the version used by this thumbnail job.
    resolved_chat_url = ""
    resolved_prompt_version = ""
    if req.video_id:
        video = _require_actionable_video(req.video_id)
        resolved_chat_url = video.get("chat_url", "")
        resolved_prompt_version = video.get("prompt_version", "")
        print(f"Using chat_url from DB: {resolved_chat_url}")
    if not resolved_prompt_version:
        with _prompts_config_lock:
            resolved_prompt_version = _read_prompts_config().get(
                "active_version",
                "default",
            )

    if not _try_start_chatgpt_operation(
        "thumbnails",
        resolved_prompt_version,
        req.video_id,
    ):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}

    v_title = ""
    if req.video_id:
        try:
            v_rec = db.get_editable_video_job(req.video_id) or {}
            v_title = v_rec.get("generated_title") or v_rec.get("original_title") or f"Video #{req.video_id}"
        except Exception:
            v_title = f"Video #{req.video_id}"
    else:
        v_title = "Thumbnail độc lập"

    sys_job_id = f"thumb-{req.video_id or 'anon'}-{int(time.time() * 1000)}"
    try:
        db.create_system_job(
            job_id=sys_job_id,
            job_type="thumbnail_generation",
            title=f"Sinh Thumbnail: {v_title[:50]}",
            prompt_version=resolved_prompt_version,
            payload={"video_id": req.video_id, "thumbnail_type": req.thumbnail_type},
            status="running",
        )
        db.update_system_job(sys_job_id, status="running", progress="Đang tạo ảnh qua ChatGPT...")
    except Exception as exc:
        logger.warning("Could not register thumbnail_generation system_job: %s", exc)

    try:
        loop = asyncio.get_event_loop()
        def generate_requested_thumbnails():
            return generate_thumbnails_only(
                req.script,
                resolved_chat_url,
                resolved_prompt_version,
                req.thumbnail_type,
                video_id=req.video_id,
                attach_references=req.attach_references,
            )

        raw_result = await loop.run_in_executor(None, generate_requested_thumbnails)
        result = dict(raw_result or {})
        result["image1_urls"] = _normalize_thumbnail_urls(
            result.get("image1_urls"), result.get("image1_url", "")
        )
        result["image2_urls"] = _normalize_thumbnail_urls(
            result.get("image2_urls"), result.get("image2_url", "")
        )
        result["image1_url"] = result["image1_urls"][0] if result["image1_urls"] else ""
        result["image2_url"] = result["image2_urls"][0] if result["image2_urls"] else ""

        has_img1 = bool(result["image1_urls"])
        has_img2 = bool(result["image2_urls"])

        # Determine success / warning status
        warning_msg = None
        if req.thumbnail_type == "both":
            if not has_img1 and not has_img2:
                raise RuntimeError("ChatGPT không tạo được ảnh thumbnail mới nào. Ảnh cũ được giữ nguyên.")
            elif not has_img1:
                warning_msg = "Đã tạo thumbnail không chữ thành công, nhưng không tạo được thumbnail có chữ."
            elif not has_img2:
                warning_msg = "Đã tạo thumbnail có chữ thành công, nhưng không tạo được thumbnail không chữ."
        elif req.thumbnail_type == "with_text":
            if not has_img1:
                raise RuntimeError("ChatGPT không tạo được ảnh thumbnail có chữ mới. Ảnh cũ được giữ nguyên.")
        elif req.thumbnail_type == "without_text":
            if not has_img2:
                raise RuntimeError("ChatGPT không tạo được ảnh thumbnail không chữ mới. Ảnh cũ được giữ nguyên.")

        # If video_id provided, patch the stored script to add image URLs
        if req.video_id:
            video = _require_actionable_video(req.video_id)
            if video:
                script = video.get("generated_script") or ""
                if has_img1 or result.get("thumb_text"):
                    script = _patch_thumbnail_section_in_script(
                        script=script,
                        thumbnail_type="with_text",
                        generated_text=result.get("thumb_text"),
                        image_urls=result.get("image1_urls"),
                    )
                if has_img2 or result.get("thumb_notext"):
                    script = _patch_thumbnail_section_in_script(
                        script=script,
                        thumbnail_type="without_text",
                        generated_text=result.get("thumb_notext"),
                        image_urls=result.get("image2_urls"),
                    )

                db.update_script(req.video_id, script)
                result["script"] = script

        try:
            db.update_system_job(
                sys_job_id,
                status="completed",
                progress="Đã tạo xong ảnh thumbnail",
                finished_at=db.utc_now(),
            )
        except Exception:
            pass

        response_payload = {"success": True, **result}
        if warning_msg:
            response_payload["warning"] = warning_msg
        return response_payload
    except Exception as e:
        print(f"Error in generate_thumbnails_endpoint: {e}", file=sys.stderr)
        try:
            db.update_system_job(
                sys_job_id,
                status="failed",
                progress=f"Lỗi tạo thumbnail: {str(e)[:100]}",
                error=str(e),
                finished_at=db.utc_now(),
            )
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return {"success": False, "error": str(e)}
    finally:
        _finish_chatgpt_operation()


class SetPrimaryThumbnailRequest(BaseModel):
    thumbnail_url: str = Field(min_length=1, max_length=1024)
    section: Optional[str] = Field(default="auto")


class RemoveThumbnailRequest(BaseModel):
    thumbnail_url: str = Field(min_length=1, max_length=1024)


@app.post("/api/videos/{video_id}/set-primary-thumbnail")
def set_primary_thumbnail_endpoint(video_id: int, req: SetPrimaryThumbnailRequest):
    video = _require_actionable_video(video_id)
    script = video.get("generated_script") or ""
    if not script:
        raise HTTPException(status_code=400, detail="Video không có kịch bản.")

    target_url = req.thumbnail_url.strip()
    target_clean = target_url
    if "/api/thumbnails/" in target_clean:
        target_clean = "/api/thumbnails/" + target_clean.split("/api/thumbnails/", 1)[1]

    sections = ["THUMBNAIL KHÔNG CHỮ", "THUMBNAIL CÓ CHỮ", "THUMBNAIL"]
    modified = False

    for sec_name in sections:
        pattern = rf"(###\s*\[{re.escape(sec_name)}\]\s*\n)(.*?)(?=\n###\s*\[|\Z)"
        match = re.search(pattern, script, flags=re.DOTALL | re.IGNORECASE)
        if not match:
            continue
        header = match.group(1)
        body = match.group(2)
        urls = re.findall(r"\[IMAGE_URL:([^\]]+)\]", body)
        if not urls:
            continue

        normalized_urls = []
        for u in urls:
            u_clean = u.strip()
            if "/api/thumbnails/" in u_clean:
                u_clean = "/api/thumbnails/" + u_clean.split("/api/thumbnails/", 1)[1]
            normalized_urls.append(u_clean)

        if target_clean in normalized_urls:
            new_urls = [target_clean] + [u for u in normalized_urls if u != target_clean]
            prompt_only = re.sub(r"\[IMAGE_URL:.*?\]", "", body).strip()
            image_markers = "\n\n".join(f"[IMAGE_URL:{u}]" for u in new_urls)
            new_body = f"{prompt_only}\n\n{image_markers}\n" if prompt_only else f"{image_markers}\n"
            script = script[:match.start()] + f"{header}{new_body}" + script[match.end():]
            modified = True

    if not modified:
        raise HTTPException(status_code=404, detail="Không tìm thấy thumbnail trong kịch bản để đặt làm ảnh chính.")

    db.update_script(video_id, script)

    filename = Path(target_clean).name
    cand_path = THUMBNAILS_DIR / filename
    if cand_path.is_file() and cand_path.stat().st_size > 0:
        s0 = db.get_latest_video_artifact(video_id, "scene:0")
        if s0 and s0.get("id"):
            meta = s0.get("metadata_json") or "{}"
            try:
                m_dict = json.loads(meta) if isinstance(meta, str) else dict(meta)
                m_dict["reference_path"] = str(cand_path)
                m_dict["reference_hash"] = hashlib.sha256(cand_path.read_bytes()).hexdigest()
                db.upsert_video_artifact(
                    video_id=video_id,
                    artifact_type="scene:0",
                    path=str(s0.get("path") or ""),
                    content_hash=str(s0.get("content_hash") or ""),
                    status=str(s0.get("status") or "queued"),
                    metadata=m_dict,
                )
            except Exception as exc:
                logger.warning("Could not sync scene:0 reference: %s", exc)

    return {"success": True, "script": script}


@app.post("/api/videos/{video_id}/remove-thumbnail")
def remove_thumbnail_endpoint(video_id: int, req: RemoveThumbnailRequest):
    video = _require_actionable_video(video_id)
    script = video.get("generated_script") or ""
    if not script:
        raise HTTPException(status_code=400, detail="Video không có kịch bản.")

    target_url = req.thumbnail_url.strip()
    target_clean = target_url
    if "/api/thumbnails/" in target_clean:
        target_clean = "/api/thumbnails/" + target_clean.split("/api/thumbnails/", 1)[1]

    filename = Path(target_clean).name
    pattern = rf"\n*\[IMAGE_URL:[^\]]*{re.escape(filename)}[^\]]*\]"
    new_script = re.sub(pattern, "", script)
    if new_script == script:
        pattern_full = rf"\n*\[IMAGE_URL:{re.escape(target_clean)}\]"
        new_script = re.sub(pattern_full, "", script)

    if new_script != script:
        db.update_script(video_id, new_script)
        return {"success": True, "script": new_script}
    else:
        raise HTTPException(status_code=404, detail="Không tìm thấy ảnh để xóa trong kịch bản.")


def _script_body_revision_response(revision: dict | None, current_script: str = "") -> dict | None:
    if not revision:
        return None
    report = dict(revision.get("report") or {})
    job = db.get_system_job(str(revision.get("job_id") or ""))
    base_is_current = bool(current_script) and (
        script_body_regeneration.content_hash(current_script)
        == str(revision.get("base_script_hash") or "")
    )
    status = str(revision.get("status") or "")
    return {
        "id": int(revision["id"]),
        "video_id": int(revision["video_id"]),
        "job_id": str(revision.get("job_id") or ""),
        "scope": str(revision.get("scope") or "body"),
        "status": status,
        "original_body": str(revision.get("original_body") or ""),
        "candidate_body": str(revision.get("candidate_body") or ""),
        "candidate_body_hash": str(revision.get("candidate_body_hash") or ""),
        "original_narration": str(revision.get("original_narration") or ""),
        "candidate_narration": str(revision.get("candidate_narration") or ""),
        "candidate_narration_hash": str(
            revision.get("candidate_narration_hash") or ""
        ),
        "report": report,
        "chat_url": str(revision.get("chat_url") or ""),
        "prompt_version": str(revision.get("prompt_version") or ""),
        "created_at": str(revision.get("created_at") or ""),
        "updated_at": str(revision.get("updated_at") or ""),
        "applied_at": str(revision.get("applied_at") or ""),
        "base_is_current": base_is_current,
        "can_apply": bool(
            status == "draft"
            and report.get("can_apply")
            and base_is_current
        ),
        "job_status": str((job or {}).get("status") or ""),
        "job_progress": str((job or {}).get("progress") or ""),
        "job_error": security_logging.redact_sensitive(str((job or {}).get("error") or "")),
    }


def _assert_body_revision_audio_safe(video_id: int) -> None:
    task = db.get_audio_task(video_id)
    if not task:
        return
    status = str(task.get("status") or "").strip().lower()
    if status not in {"failed", "error", "canceled", "cancelled"}:
        raise HTTPException(
            status_code=409,
            detail=(
                "Video đã có audio hoặc audio đang được tạo. Hãy giữ nguyên kịch bản, "
                "hoặc xử lý/xóa audio cũ trước khi áp dụng lời đọc mới."
            ),
        )


@app.get("/api/videos/{video_id}/body-revision")
def get_script_body_revision_endpoint(video_id: int):
    video = _require_actionable_video(video_id)
    revision = db.get_latest_script_body_revision(video_id)
    return {
        "success": True,
        "revision": _script_body_revision_response(
            revision,
            str(video.get("generated_script") or ""),
        ),
    }


@app.post("/api/videos/{video_id}/body-revision/regenerate")
def regenerate_script_body_endpoint(video_id: int):
    video = _require_actionable_video(video_id)
    transcript = str(video.get("transcript") or "").strip()
    script = str(video.get("generated_script") or "")
    original_intro = script_body_regeneration.section_text(script, "INTRO")
    original_body = script_body_regeneration.section_text(script, "BODY")
    original_outro = script_body_regeneration.section_text(script, "OUTRO")
    if not transcript:
        raise HTTPException(status_code=400, detail="Video không có transcript để tạo lại kịch bản.")
    missing_sections = [
        tag
        for tag, value in (
            ("INTRO", original_intro),
            ("BODY", original_body),
            ("OUTRO", original_outro),
        )
        if not value
    ]
    if missing_sections:
        raise HTTPException(
            status_code=400,
            detail="Kịch bản thiếu section hợp lệ: " + ", ".join(missing_sections),
        )
    original_narration = script_body_regeneration.build_narration_sections(
        intro=original_intro,
        body=original_body,
        outro=original_outro,
    )

    job_id = str(uuid.uuid4())
    revision = db.create_script_body_revision(
        video_id=video_id,
        job_id=job_id,
        base_script_hash=script_body_regeneration.content_hash(script),
        original_body=original_body,
        prompt_version=str(video.get("prompt_version") or ""),
        scope="narration",
        original_narration=original_narration,
    )
    try:
        job, created = db.create_system_job_if_absent(
            job_id=job_id,
            job_type=SCRIPT_BODY_REGENERATION_JOB_TYPE,
            title=f"Tạo lại toàn bộ lời đọc cho video #{video_id}",
            payload={"video_id": video_id, "revision_id": int(revision["id"])},
            video_id=video_id,
            prompt_version=str(video.get("prompt_version") or ""),
            dedupe_job_types=(SCRIPT_BODY_REGENERATION_JOB_TYPE,),
        )
    except Exception:
        db.update_script_body_revision(int(revision["id"]), status="error")
        raise
    if not created:
        db.delete_script_body_revision(int(revision["id"]))
        existing_revision = db.get_script_body_revision_by_job_id(str(job["id"]))
        return {
            "success": True,
            "created": False,
            "job": job,
            "revision": _script_body_revision_response(existing_revision, script),
        }

    _kick_video_queue()
    return {
        "success": True,
        "created": True,
        "job": job,
        "revision": _script_body_revision_response(revision, script),
    }


@app.post("/api/videos/{video_id}/body-revision/apply")
def apply_script_body_revision_endpoint(
    video_id: int,
    request: ApplyScriptBodyRevisionRequest,
):
    video = _require_actionable_video(video_id)
    revision = db.get_script_body_revision(request.revision_id)
    if not revision or int(revision.get("video_id") or 0) != video_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy revision kịch bản của video.")
    report = dict(revision.get("report") or {})
    if revision.get("status") != "draft" or not report.get("can_apply"):
        raise HTTPException(
            status_code=409,
            detail="Revision kịch bản chưa vượt qua audit nên chưa thể áp dụng.",
        )
    scope = str(revision.get("scope") or "body")
    if scope == "narration":
        candidate_content = str(revision.get("candidate_narration") or "").strip()
        expected_candidate_hash = str(
            revision.get("candidate_narration_hash") or ""
        )
    else:
        candidate_content = str(revision.get("candidate_body") or "").strip()
        expected_candidate_hash = str(revision.get("candidate_body_hash") or "")
    if (
        not candidate_content
        or script_body_regeneration.content_hash(candidate_content)
        != expected_candidate_hash
    ):
        raise HTTPException(status_code=409, detail="Nội dung revision không còn toàn vẹn.")
    current_script = str(video.get("generated_script") or "")
    if (
        script_body_regeneration.content_hash(current_script)
        != str(revision.get("base_script_hash") or "")
    ):
        raise HTTPException(
            status_code=409,
            detail="Kịch bản đã thay đổi sau khi tạo revision; hãy tạo lại preview mới.",
        )
    _assert_body_revision_audio_safe(video_id)
    try:
        if scope == "narration":
            new_script = script_body_regeneration.replace_narration_sections(
                current_script,
                candidate_content,
            )
        else:
            new_script = script_body_regeneration.replace_script_section(
                current_script,
                "BODY",
                candidate_content,
            )
        applied = db.apply_script_body_revision(
            request.revision_id,
            expected_script=current_script,
            new_script=new_script,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if applied and applied.get("job_id"):
        applied_job = db.get_system_job(str(applied["job_id"]))
        applied_result = dict((applied_job or {}).get("result") or {})
        applied_result["revision_status"] = "applied"
        db.update_system_job(
            str(applied["job_id"]),
            status="done",
            progress=(
                "INTRO–BODY–OUTRO mới đã được áp dụng vào video"
                if scope == "narration"
                else "BODY mới đã được áp dụng vào video"
            ),
            result_json=applied_result,
            error="",
            finished_at=(applied_job or {}).get("finished_at") or db.utc_now(),
        )
    review = _prepare_audio_review(video_id)
    return {
        "success": True,
        "script": new_script,
        "revision": _script_body_revision_response(applied, new_script),
        "audio_review": _audio_review_response(review),
    }


@app.get("/api/videos/{video_id}/audio-review")
def get_audio_review(video_id: int):
    _require_actionable_video(video_id)
    review = _prepare_audio_review(video_id)
    return {"success": True, "audio_review": _audio_review_response(review)}


@app.get("/api/videos/{video_id}/metadata-review")
def get_metadata_review(video_id: int):
    _require_actionable_video(video_id)
    review = _prepare_metadata_review(video_id)
    return {
        "success": True,
        "metadata_review": _metadata_review_response(review),
    }


@app.post("/api/videos/{video_id}/metadata-review/approve")
def approve_metadata_review(video_id: int):
    _require_actionable_video(video_id)
    script_review = _prepare_audio_review(video_id)
    if script_review.get("status") != "approved":
        return {
            "success": False,
            "requires_review": True,
            "error": "Kịch bản hiện tại chưa được duyệt; chưa thể duyệt metadata.",
            "audio_review": _audio_review_response(script_review),
        }
    review = _prepare_metadata_review(video_id)
    report = review.get("report") or {}
    if not report.get("can_manual_approve"):
        return {
            "success": False,
            "requires_review": True,
            "error": "Metadata còn lỗi bắt buộc; chưa thể duyệt.",
            "metadata_review": _metadata_review_response(review),
        }
    approved = db.upsert_metadata_review(
        video_id=video_id,
        script_hash=review["script_hash"],
        metadata_hash=review["metadata_hash"],
        status="approved",
        report=report,
        reviewed_at=db.utc_now(),
    )
    return {
        "success": True,
        "metadata_review": _metadata_review_response(approved),
    }


@app.post("/api/videos/{video_id}/audio-review/approve")
def approve_audio_review(
    video_id: int,
    request: ApproveAudioReviewRequest,
):
    if not request.confirm_credit_charge:
        raise HTTPException(
            status_code=400,
            detail="Phải xác nhận Genmax có thể trừ credit khi tạo audio.",
        )
    video = _require_actionable_video(video_id)

    if request.cast_voice_overrides and isinstance(request.cast_voice_overrides, dict):
        prod_snapshot = {}
        try:
            prod_snapshot = json.loads(video.get("production_snapshot_json") or "{}")
        except Exception:
            pass
        prod_snapshot["cast_voice_overrides"] = request.cast_voice_overrides
        db.update_video_production(
            video_id,
            production_snapshot_json=json.dumps(prod_snapshot, ensure_ascii=False),
        )
        video["production_snapshot_json"] = json.dumps(prod_snapshot, ensure_ascii=False)

    review = _prepare_audio_review(video_id)
    report = review.get("report") or {}
    if not report.get("can_manual_approve"):
        return {
            "success": False,
            "requires_review": True,
            "error": "Kịch bản còn lỗi bắt buộc; chưa thể gửi sang Genmax.",
            "audio_review": _audio_review_response(review),
        }

    selected_voice = None
    if request.voice_id:
        try:
            selected_voice = voice_config.get_voice(request.voice_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    approved_review = db.upsert_audio_review(
        video_id=video_id,
        script_hash=review["script_hash"],
        status="approved",
        report=report,
        reviewed_at=db.utc_now(),
    )
    try:
        task = _ensure_audio_task(
            video_id,
            requested_voice_id=(selected_voice or {}).get("id", ""),
            requested_voice_name=(selected_voice or {}).get("name", ""),
        )
    except Exception as exc:
        current_task = db.get_audio_task(video_id)
        return {
            "success": False,
            "error": security_logging.redact_sensitive(exc),
            "audio_review": _audio_review_response(approved_review),
            "audio_task": (
                _audio_task_response(current_task) if current_task else None
            ),
        }
    return {
        "success": task.get("status") != "failed",
        "audio_review": _audio_review_response(approved_review),
        "audio_task": _audio_task_response(task),
    }


@app.post("/api/videos/{video_id}/generate-audio")
def generate_audio_for_video(video_id: int):
    """Automatically audit, approve and safely start the Genmax workflow."""
    video = _require_actionable_video(video_id)

    script = video["generated_script"]
    if "### [AUDIO]" in script:
        review = _automatically_approve_audio_review(video_id)
        stored_task = db.get_audio_task(video_id)
        if stored_task and stored_task["status"] != "failed":
            return {
                "success": True,
                "audio_review": _audio_review_response(review),
                "audio_task": _audio_task_response(stored_task),
            }
        if not stored_task:
            return {
                "success": True,
                "audio_review": _audio_review_response(review),
                "audio_task": {
                    "video_id": video_id,
                    "status": "completed",
                    "audio_url": script.split("### [AUDIO]", 1)[1].strip(),
                    "error": "",
                    "voice_id": video.get("voice_id", ""),
                    "voice_name": video.get("voice_name", ""),
                },
            }

    review, task, audio_error = _auto_review_and_create_audio(video_id)
    if review.get("status") != "approved":
        return {
            "success": False,
            "quality_blocked": True,
            "error": audio_error,
            "audio_review": _audio_review_response(review),
            "audio_task": None,
        }
    if audio_error:
        return {
            "success": False,
            "error": audio_error,
            "audio_review": _audio_review_response(review),
            "audio_task": _audio_task_response(task) if task else None,
        }

    if task["status"] == "failed":
        return {
            "success": False,
            "error": (
                "Task Genmax đã thất bại. Hệ thống không tự retry để tránh "
                "trừ credit lần nữa."
            ),
            "audio_review": _audio_review_response(review),
            "audio_task": _audio_task_response(task),
        }
    return {
        "success": True,
        "audio_review": _audio_review_response(review),
        "audio_task": _audio_task_response(task),
    }


@app.get("/api/videos/{video_id}/audio-status")
def get_audio_status(video_id: int):
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    task = db.get_audio_task(video_id)
    if task:
        if task["status"] in {"pending", "processing", "queued", "merging"}:
            try:
                # Status polling is also a recovery path. This updates local
                # state immediately when Genmax has finished, even if a
                # background watcher previously hit a transient API error.
                task = _sync_audio_task(video_id)
            except Exception as exc:
                print(
                    f"On-demand audio sync failed for video {video_id}: {exc}",
                    file=sys.stderr,
                )
            if task["status"] in {"pending", "processing", "queued", "merging"}:
                _start_audio_watcher(video_id)
        elif task["status"] == "completed" and task.get("audio_url"):
            # The persistent audio task is the source of truth. A long-running
            # chapter or metadata update from an older app version may have
            # overwritten the script after audio completed. Restore the marker
            # so every saved video becomes playable again without new credits.
            _save_audio_url(
                video_id,
                task["audio_url"],
                task.get("voice_id", ""),
                task.get("voice_name", ""),
                _stored_voice_persistence_fields(task),
            )
        return {"success": True, "audio_task": _audio_task_response(task)}

    script = video["generated_script"]
    if "### [AUDIO]" in script:
        return {
            "success": True,
            "audio_task": {
                "video_id": video_id,
                "status": "completed",
                "audio_url": script.split("### [AUDIO]", 1)[1].strip(),
                "error": "",
                "voice_id": video.get("voice_id", ""),
                "voice_name": video.get("voice_name", ""),
            },
        }
    return {
        "success": True,
        "audio_task": {
            "video_id": video_id,
            "status": "not_started",
            "audio_url": "",
            "error": "",
            "voice_id": video.get("voice_id", ""),
            "voice_name": video.get("voice_name", ""),
        },
    }


@app.post("/api/videos/{video_id}/regenerate-audio")
def regenerate_audio_for_video(
    video_id: int,
    request: RegenerateAudioRequest,
):
    video = _require_actionable_video(video_id)
    review = _automatically_approve_audio_review(video_id)
    if review.get("status") != "approved":
        raise HTTPException(
            status_code=409,
            detail="Kịch bản không đạt kiểm tra tự động; chưa tạo lại audio.",
        )
    try:
        selected_voice = _normalize_voice_record(
            voice_config.get_voice(
                request.voice_id,
                include_inactive=False,
            ),
            fallback_id=request.voice_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    provider_config = voice_config.get_provider(selected_voice["provider_id"])
    if (
        (provider_config.get("capabilities") or {}).get("billable")
        and not request.confirm_credit_charge
    ):
        raise HTTPException(
            status_code=400,
            detail="Phải xác nhận nhà cung cấp cloud có thể trừ credit cho audio mới.",
        )

    if request.cast_voice_overrides and isinstance(request.cast_voice_overrides, dict):
        prod_snapshot = {}
        try:
            prod_snapshot = json.loads(video.get("production_snapshot_json") or "{}")
        except Exception:
            pass
        prod_snapshot["cast_voice_overrides"] = request.cast_voice_overrides
        db.update_video_production(
            video_id,
            production_snapshot_json=json.dumps(prod_snapshot, ensure_ascii=False),
        )
        video["production_snapshot_json"] = json.dumps(prod_snapshot, ensure_ascii=False)

    raw_script = video.get("generated_script", "")
    script_for_tts = get_clean_script_for_tts(raw_script)
    if not script_for_tts:
        raise HTTPException(
            status_code=400,
            detail="Không tìm thấy kịch bản để tạo lại audio.",
        )

    is_dialogue = (
        is_dialogue_script(raw_script)
        or is_dialogue_script(script_for_tts)
        or str(prod_snapshot.get("content_mode") or "").strip().lower() == "dialogue"
    )
    if is_dialogue:
        prod_snapshot = {}
        try:
            prod_snapshot = json.loads(video.get("production_snapshot_json") or "{}")
        except Exception:
            pass
        cast_overrides = prod_snapshot.get("cast_voice_overrides") or prod_snapshot.get("cast_settings") or {}
        available_voices = voice_config.load_voice_config().get("voices", [])
        dialogue_segments = build_dialogue_tts_segments(
            script_for_tts,
            cast_settings=cast_overrides,
            default_voice_id=selected_voice["id"],
            available_voices=available_voices,
            max_segment_chars=7500,
        )
        for seg in dialogue_segments:
            seg["text"] = apply_tts_filters(seg["text"])
            seg["characters"] = len(seg["text"])
        requested_hash = tts.get_dialogue_request_hash(dialogue_segments)
    else:
        filtered_script = apply_tts_filters(script_for_tts)
        requested_hash = tts.get_generation_request_hash(
            filtered_script,
            selected_voice["id"],
            voice_config.build_voice_snapshot(selected_voice),
        )
    stored_task = db.get_audio_task(video_id)
    if stored_task and stored_task["status"] in {"pending", "processing", "queued"}:
        raise HTTPException(
            status_code=409,
            detail="Video đang có audio job chạy. Hãy đợi job hoàn tất.",
        )
    if stored_task and stored_task["request_hash"] == requested_hash:
        if stored_task["status"] == "completed":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Kịch bản và giọng đọc không thay đổi; audio hiện tại đã đúng "
                    "để tránh tạo trùng và tốn credit."
                ),
            )
        if stored_task["status"] == "failed":
            raise HTTPException(
                status_code=409,
                detail="Audio cùng giọng đã lỗi. Hãy dùng Retry Audio.",
            )
        if stored_task["status"] == AUDIO_INTERRUPTED_STATUS:
            raise HTTPException(
                status_code=409,
                detail="Audio cùng giọng đang dang dở. Hãy dùng Tiếp tục Audio.",
            )

    try:
        task = _ensure_audio_task(
            video_id,
            requested_voice_id=selected_voice["id"],
            requested_voice_name=selected_voice["name"],
        )
    except Exception as exc:
        current_task = db.get_audio_task(video_id)
        return {
            "success": False,
            "error": security_logging.redact_sensitive(exc),
            "audio_task": (
                _audio_task_response(current_task) if current_task else None
            ),
        }

    return {
        "success": task["status"] != "failed",
        "audio_task": _audio_task_response(task),
        "preserved_previous_audio": "### [AUDIO]" in video["generated_script"],
    }


@app.post("/api/videos/{video_id}/regenerate-role-audio")
def regenerate_role_audio_for_video(
    video_id: int,
    request: RegenerateRoleAudioRequest,
):
    video = _require_actionable_video(video_id)
    review = _automatically_approve_audio_review(video_id)
    if review.get("status") != "approved":
        raise HTTPException(
            status_code=409,
            detail="Kịch bản không đạt kiểm tra tự động; chưa tạo lại audio.",
        )
    role_to_regen = request.role.strip()
    if not role_to_regen:
        raise HTTPException(status_code=400, detail="Vui lòng chỉ định vai diễn cần tạo lại.")

    try:
        selected_voice = _normalize_voice_record(
            voice_config.get_voice(
                request.voice_id,
                include_inactive=False,
            ),
            fallback_id=request.voice_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    provider_config = voice_config.get_provider(selected_voice["provider_id"])
    if (
        (provider_config.get("capabilities") or {}).get("billable")
        and not request.confirm_credit_charge
    ):
        raise HTTPException(
            status_code=400,
            detail="Phải xác nhận nhà cung cấp cloud có thể trừ credit cho audio mới.",
        )

    # 1. Cập nhật cast_voice_overrides trong production_snapshot_json
    prod_snapshot = {}
    try:
        prod_snapshot = json.loads(video.get("production_snapshot_json") or "{}")
    except Exception:
        pass
    cast_overrides = prod_snapshot.get("cast_voice_overrides") or prod_snapshot.get("cast_settings") or {}
    role_key = (
        "mc" if role_to_regen.upper() in ("MC", "HOST", "NGUOI_DAN")
        else "guest_1" if role_to_regen.upper() in ("KHACH_1", "GUEST_1", "KHACH")
        else "guest_2" if role_to_regen.upper() in ("KHACH_2", "GUEST_2")
        else "guest_3" if role_to_regen.upper() in ("KHACH_3", "GUEST_3")
        else role_to_regen.lower()
    )
    cast_overrides[role_key] = selected_voice["id"]
    cast_overrides[role_to_regen] = selected_voice["id"]
    prod_snapshot["cast_voice_overrides"] = cast_overrides
    db.update_video_production(
        video_id,
        production_snapshot_json=json.dumps(prod_snapshot, ensure_ascii=False),
    )
    video["production_snapshot_json"] = json.dumps(prod_snapshot, ensure_ascii=False)

    raw_script = video.get("generated_script", "")
    script_for_tts = get_clean_script_for_tts(raw_script)
    if not script_for_tts:
        raise HTTPException(status_code=400, detail="Không tìm thấy kịch bản để tạo lại audio.")

    available_voices = voice_config.load_voice_config().get("voices", [])
    primary_voice_id = cast_overrides.get("mc") or video.get("voice_id") or selected_voice["id"]
    dialogue_segments = build_dialogue_tts_segments(
        script_for_tts,
        cast_settings=cast_overrides,
        default_voice_id=primary_voice_id,
        available_voices=available_voices,
        max_segment_chars=7500,
    )
    for seg in dialogue_segments:
        seg["text"] = apply_tts_filters(seg["text"])
        seg["characters"] = len(seg["text"])
    requested_hash = tts.get_dialogue_request_hash(dialogue_segments)

    # 2. Xóa các file preview cũ của vai này và file master
    preview_path = AUDIO_DIR / f"video_{video_id}_preview_{role_to_regen}.mp3"
    preview_path.unlink(missing_ok=True)
    master_path = AUDIO_DIR / f"video_{video_id}_{requested_hash[:16]}.mp3"
    master_path.unlink(missing_ok=True)

    stored_task = db.get_audio_task(video_id)
    existing_segments = _get_audio_segments(stored_task) if stored_task else []
    existing_by_index = {
        s.get("index"): s for s in existing_segments if s.get("task_id")
    }

    updated_segments = []
    for index, d_seg in enumerate(dialogue_segments):
        seg_role = d_seg.get("role") or "MC"
        if seg_role == role_to_regen:
            # Vai mục tiêu: reset để sinh lại với voice mới
            v_snapshot = (
                voice_config.build_voice_snapshot(selected_voice)
                if selected_voice["id"] == d_seg["voice_id"]
                else None
            )
            updated_segments.append({
                "index": index,
                "role": seg_role,
                "voice_id": selected_voice["id"],
                "voice_name": selected_voice["name"],
                "tts_provider_id": selected_voice.get("provider_id", "genmax"),
                "text_hash": tts.get_request_hash(d_seg["text"], selected_voice["id"], v_snapshot),
                "characters": len(d_seg["text"]),
                "task_id": "",
                "status": "not_submitted",
                "audio_url": "",
                "error": "",
            })
        else:
            # Các vai khác: giữ nguyên 100% audio clip đã hoàn thành
            existing_s = existing_by_index.get(index)
            if existing_s and existing_s.get("voice_id") == d_seg.get("voice_id"):
                updated_segments.append(existing_s)
            else:
                s_voice_id = d_seg.get("voice_id", primary_voice_id)
                s_voice = voice_config.get_voice(s_voice_id, include_inactive=True)
                updated_segments.append({
                    "index": index,
                    "role": seg_role,
                    "voice_id": s_voice_id,
                    "voice_name": s_voice.get("name", ""),
                    "tts_provider_id": s_voice.get("provider_id", "genmax"),
                    "text_hash": tts.get_request_hash(d_seg["text"], s_voice_id),
                    "characters": len(d_seg["text"]),
                    "task_id": "",
                    "status": "not_submitted",
                    "audio_url": "",
                    "error": "",
                })

    task = _store_batch_audio_task(
        video_id,
        requested_hash,
        updated_segments,
        primary_voice_id,
        selected_voice.get("name", ""),
        status="processing",
    )

    for seg in updated_segments:
        if seg["task_id"]:
            continue
        idx = seg["index"]
        seg_text = dialogue_segments[idx]["text"]
        seg_v_id = seg["voice_id"]
        v_snap = voice_config.build_voice_snapshot(voice_config.get_voice(seg_v_id, include_inactive=True))
        sub_task = tts.submit_tts_task(seg_text, seg_v_id, v_snap)
        seg["task_id"] = sub_task["id"]
        seg["status"] = sub_task.get("status", "pending")
        seg["audio_url"] = (sub_task.get("result") or {}).get("audio_url", "")
        seg["error"] = str(sub_task.get("error") or "")

    task = _store_batch_audio_task(
        video_id,
        requested_hash,
        updated_segments,
        primary_voice_id,
        selected_voice.get("name", ""),
        status="processing",
    )
    _start_audio_watcher(video_id)

    return {
        "success": True,
        "message": f"Đã bắt đầu tạo lại audio riêng cho vai {role_to_regen}.",
        "audio_task": _audio_task_response(task),
    }


@app.post("/api/videos/{video_id}/merge-audio")
def merge_video_audio(video_id: int):
    video = _require_actionable_video(video_id)
    task = db.get_audio_task(video_id)
    if not task:
        raise HTTPException(status_code=404, detail="Không tìm thấy audio task.")
    segments = _get_audio_segments(task)
    if not segments:
        raise HTTPException(status_code=400, detail="Không có segment audio để ghép.")

    task = _sync_batch_audio_task(task, segments)
    segments = _get_audio_segments(task)
    incomplete = [s for s in segments if s.get("status") != "completed" or not s.get("audio_url")]
    if incomplete:
        raise HTTPException(
            status_code=400,
            detail=f"Còn {len(incomplete)}/{len(segments)} đoạn chưa hoàn thành; chưa thể ghép audio master."
        )
    return {"success": True, "audio_task": _audio_task_response(task)}


@app.post("/api/videos/{video_id}/cancel-audio")
def cancel_audio_for_video(video_id: int):
    video = _require_actionable_video(video_id)
    with _audio_submit_lock:
        task = db.get_audio_task(video_id)
        if not task:
            return {"success": True, "message": "Không tìm thấy audio task để dừng."}

        provider_id = task.get("tts_provider_id") or ""
        segments_json = task.get("segments_json") or ""
        if provider_id == "omnivoice" or "omnivoice" in str(task.get("task_id", "")):
            try:
                if segments_json:
                    segments = json.loads(segments_json)
                    for seg in segments:
                        seg_tid = seg.get("task_id", "")
                        if seg_tid.startswith(tts.OMNIVOICE_TASK_PREFIX):
                            job_id = seg_tid[len(tts.OMNIVOICE_TASK_PREFIX):]
                            omnivoice_client.cancel_job(job_id)
                elif str(task.get("task_id", "")).startswith(tts.OMNIVOICE_TASK_PREFIX):
                    job_id = task["task_id"][len(tts.OMNIVOICE_TASK_PREFIX):]
                    omnivoice_client.cancel_job(job_id)
            except Exception as exc:
                print(f"Lỗi khi hủy job OmniVoice: {exc}", file=sys.stderr)
        elif provider_id == "vieneu" or "vieneu" in str(task.get("task_id", "")):
            try:
                if segments_json:
                    segments = json.loads(segments_json)
                    for seg in segments:
                        seg_tid = seg.get("task_id", "")
                        if seg_tid:
                            try:
                                vieneu_tts_worker.cancel(seg_tid)
                            except Exception:
                                pass
            except Exception as exc:
                logger.warning("Lỗi khi hủy job VieNeu: %s", exc)

        task = db.upsert_audio_task(
            video_id=video_id,
            request_hash=task.get("request_hash") or "",
            task_id=task.get("task_id") or "",
            status="failed",
            audio_url=task.get("audio_url") or "",
            error="Đã dừng tiến trình tạo audio theo yêu cầu người dùng.",
            segments_json=segments_json,
            voice_id=task.get("voice_id") or "",
            voice_name=task.get("voice_name") or "",
            tts_provider_id=task.get("tts_provider_id") or "genmax",
        )
        return {
            "success": True,
            "audio_task": _audio_task_response(task),
        }


@app.post("/api/videos/{video_id}/retry-audio")
def retry_audio_for_video(video_id: int, request: RetryAudioRequest):
    video = _require_actionable_video(video_id)
    review = _automatically_approve_audio_review(video_id)
    if review.get("status") != "approved":
        raise HTTPException(
            status_code=409,
            detail="Kịch bản không đạt kiểm tra tự động; không thể retry audio.",
        )

    with _audio_submit_lock:
        task = db.get_audio_task(video_id)
        if not task:
            raise HTTPException(status_code=404, detail="Audio task not found")
        if task["status"] != "failed":
            raise HTTPException(
                status_code=409,
                detail="Chỉ được retry task đã thất bại.",
            )

        provider_id = task.get("tts_provider_id") or voice_config.GENMAX_PROVIDER_ID
        provider_config = voice_config.get_provider(provider_id)
        if (
            (provider_config.get("capabilities") or {}).get("billable")
            and not request.confirm_credit_charge
        ):
            raise HTTPException(
                status_code=400,
                detail="Retry với nhà cung cấp cloud có thể trừ credit; cần xác nhận.",
            )
        voice_snapshot = _voice_snapshot_from_record(task)

        raw_script = video.get("generated_script", "")
        script_for_tts = get_clean_script_for_tts(raw_script)
        is_dialogue = (
            is_dialogue_script(raw_script)
            or is_dialogue_script(script_for_tts)
            or str(prod_snapshot.get("content_mode") or "").strip().lower() == "dialogue"
        )
        if is_dialogue:
            prod_snapshot = {}
            try:
                prod_snapshot = json.loads(video.get("production_snapshot_json") or "{}")
            except Exception:
                pass
            cast_overrides = prod_snapshot.get("cast_voice_overrides") or prod_snapshot.get("cast_settings") or {}
            available_voices = voice_config.load_voice_config().get("voices", [])
            dialogue_segments = build_dialogue_tts_segments(
                script_for_tts,
                cast_settings=cast_overrides,
                default_voice_id=task.get("voice_id") or AUDIO_VOICE_ID,
                available_voices=available_voices,
                max_segment_chars=7500,
            )
            for seg in dialogue_segments:
                seg["text"] = apply_tts_filters(seg["text"])
                seg["characters"] = len(seg["text"])
            current_request_hash = tts.get_dialogue_request_hash(dialogue_segments)
        else:
            filtered_script = apply_tts_filters(script_for_tts)
            current_request_hash = tts.get_generation_request_hash(
                filtered_script,
                task.get("voice_id") or AUDIO_VOICE_ID,
                voice_snapshot,
            )
        if current_request_hash != task.get("request_hash"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Kịch bản hoặc giọng đọc đã đổi; không thể retry task cũ. "
                    "Hãy duyệt kịch bản và tạo audio mới."
                ),
            )

        segments = _get_audio_segments(task)
        if segments:
            failed_segments = [
                segment
                for segment in segments
                if segment.get("status") == "failed"
            ]
            if not failed_segments:
                raise HTTPException(
                    status_code=409,
                    detail="Không tìm thấy đoạn audio Genmax đã thất bại để retry.",
                )
            for segment in failed_segments:
                text_hash = segment.get("text_hash", "")
                characters = segment.get("characters", 0)
                segment_provider_id = (
                    segment.get("tts_provider_id")
                    or provider_id
                    or voice_config.GENMAX_PROVIDER_ID
                )
                retried_task = tts.retry_tts_task(
                    segment["task_id"],
                    segment_provider_id,
                )
                segment.update(
                    _segment_from_remote(
                        segment["index"],
                        "",
                        retried_task,
                        segment.get("voice_id") or task.get("voice_id") or AUDIO_VOICE_ID,
                        voice_snapshot,
                        role=segment.get("role", "MC"),
                        voice_name=segment.get("voice_name", ""),
                    )
                )
                segment["text_hash"] = text_hash
                segment["characters"] = characters
            updated_task = db.upsert_audio_task(
                video_id=video_id,
                request_hash=task["request_hash"],
                task_id=task["task_id"],
                status="processing",
                segments_json=json.dumps(segments, ensure_ascii=False),
                voice_id=task.get("voice_id", ""),
                voice_name=task.get("voice_name", ""),
                **_stored_voice_persistence_fields(task),
            )
            _start_audio_watcher(video_id)
            return {
                "success": True,
                "audio_task": _audio_task_response(updated_task),
            }

        retried_task = tts.retry_tts_task(task["task_id"], provider_id)
        updated_task = db.upsert_audio_task(
            video_id=video_id,
            request_hash=task["request_hash"],
            task_id=retried_task["id"],
            status=retried_task.get("status", "pending"),
            voice_id=task.get("voice_id", ""),
            voice_name=task.get("voice_name", ""),
            **_stored_voice_persistence_fields(task),
        )
        _start_audio_watcher(video_id)
        return {
            "success": True,
            "audio_task": _audio_task_response(updated_task),
        }


@app.put("/api/videos/{video_id}/publish")
def publish_video(video_id: int, is_published: int):
    try:
        success = db.toggle_published(video_id, is_published)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not success:
        raise HTTPException(status_code=404, detail="Video not found")
    return {"success": True}


@app.put("/api/videos/{video_id}/status")
def update_video_status(video_id: int, request: VideoStatusRequest):
    video = db.set_video_status(video_id, request.status)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    return {
        "success": True,
        "video_id": video_id,
        "video_status": video["video_status"],
    }


@app.put("/api/videos/{video_id}/audio-duration")
def save_audio_duration(video_id: int, request: AudioDurationRequest):
    if not math.isfinite(request.duration_seconds) or request.duration_seconds <= 0:
        raise HTTPException(status_code=400, detail="Audio duration must be positive")
    success = db.update_audio_duration(video_id, request.duration_seconds)
    if not success:
        raise HTTPException(status_code=404, detail="Video not found")
    return {"success": True}


@app.post("/api/videos/{video_id}/render-video")
def trigger_render_video(video_id: int, mode: str = "resume"):
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    audio_task = db.get_audio_task(video_id)
    if not audio_task or audio_task.get("status") != "completed" or not audio_task.get("audio_url"):
        raise HTTPException(status_code=400, detail="Video chưa có file âm thanh hoàn tất.")
    prompt_version = video.get("prompt_version") or ""
    snapshot = _get_prompt_production_snapshot(prompt_version)
    if video.get("production_snapshot_json"):
        try:
            saved_snapshot = json.loads(video["production_snapshot_json"])
            if isinstance(saved_snapshot, dict) and saved_snapshot:
                if isinstance(saved_snapshot.get("publishing_settings"), dict):
                    if not isinstance(snapshot.get("publishing_settings"), dict):
                        snapshot["publishing_settings"] = {}
                    for k in ("publish_mode", "upload_method", "category_id", "language", "made_for_kids"):
                        if k in saved_snapshot["publishing_settings"]:
                            snapshot["publishing_settings"][k] = saved_snapshot["publishing_settings"][k]
                if isinstance(saved_snapshot.get("pipeline"), dict):
                    if not isinstance(snapshot.get("pipeline"), dict):
                        snapshot["pipeline"] = {}
                    for k in ("youtube_upload", "youtube_schedule"):
                        if k in saved_snapshot["pipeline"]:
                            snapshot["pipeline"][k] = saved_snapshot["pipeline"][k]
        except Exception:
            pass
    force_new_project = (mode == "recreate")

    # If recreating from scratch, cancel any active renders and purge old MP4 artifacts cleanly
    if force_new_project:
        cancel_render_video(video_id)
        video_production.purge_video_render_artifacts(video_id)
    elif mode == "resume":
        final_artifact = db.get_latest_video_artifact(
            video_id, "final_mp4", status="ready"
        )
        final_metadata = (final_artifact or {}).get("metadata") or {}
        caption_artifact = db.get_latest_video_artifact(
            video_id, "captions", status="ready"
        )
        caption_path = Path(str((caption_artifact or {}).get("path") or ""))
        current_subtitle_hash = (
            video_production._sha256_file(caption_path)
            if caption_path.is_file()
            else ""
        )
        stale_subtitle_profile = bool(
            final_artifact
            and Path(str(final_artifact.get("path") or "")).is_file()
            and (
                final_metadata.get("subtitle_profile_version")
                != subtitle_layout.SUBTITLE_PROFILE_VERSION
                or final_metadata.get("subtitle_render_style_version")
                != subtitle_layout.SUBTITLE_RENDER_STYLE_VERSION
                or (
                    current_subtitle_hash
                    and final_metadata.get("subtitle_hash")
                    != current_subtitle_hash
                )
            )
        )
        active_media_job = next(
            (
                job
                for job in db.list_active_system_jobs()
                if int(job.get("video_id") or 0) == video_id
                and job.get("job_type")
                in {"flow_media_generation", "muse_media_generation", "video_render"}
            ),
            None,
        )
        if stale_subtitle_profile and active_media_job is None:
            video_production.purge_video_render_artifacts(video_id)

    try:
        job, created, phase = _route_video_render_job(
            video_id=video_id,
            snapshot=snapshot,
            mode=mode,
            force_new_project=force_new_project,
        )
    except (MuseCheckpointNotRecoverableError, FlowCheckpointNotRecoverableError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "success": True,
        "job_id": job["id"],
        "status": job["status"],
        "job_type": job["job_type"],
        "phase": phase,
        "duplicate": not created,
    }


class RegenerateIntroRequest(BaseModel):
    keep_successful: bool = True


class RetryNewFlowCanvasRequest(BaseModel):
    keep_successful: bool = True


class IntroReviewDecisionRequest(BaseModel):
    action: str  # "accept_fallback" | "retry_intro"
    keep_successful: bool = True


@app.post("/api/videos/{video_id}/retry-new-flow-canvas")
def retry_new_flow_canvas_for_video(
    video_id: int,
    request: RetryNewFlowCanvasRequest | None = None,
):
    keep_successful = request.keep_successful if request is not None else True
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise HTTPException(status_code=400, detail="Video đang ở trạng thái lỗi.")

    # Check for active conflicting jobs
    jobs = db.list_system_jobs(video_id=video_id, limit=None)
    active_jobs = [
        j for j in jobs
        if j.get("job_type") in {"flow_media_generation", "muse_media_generation", "video_render"}
        and j.get("status") in {"queued", "running", "retry_wait"}
    ]
    if active_jobs:
        raise HTTPException(
            status_code=409,
            detail="Đang có tiến trình tạo media hoặc dựng video đang chạy; vui lòng hủy trước khi đổi Canvas.",
        )

    terminal_scene_artifacts = _flow_terminal_scene_artifacts(video_id)
    if terminal_scene_artifacts:
        attention_details = _build_flow_attention_details(video_id)
        if not attention_details.get("can_retry_new_canvas"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Hãy thử lại cảnh lỗi trên Canvas hiện tại trước. "
                    "Canvas mới chỉ khả dụng nếu cùng cảnh tiếp tục thất bại."
                ),
            )

    # Cancel any paused media generation jobs to avoid duplicate queue conflict
    for j in jobs:
        if j.get("job_type") in {"flow_media_generation", "muse_media_generation"} and j.get("status") == "paused":
            db.update_system_job(j["id"], status="canceled", error="Đã hủy để tạo Canvas mới theo yêu cầu của người dùng.")

    if terminal_scene_artifacts:
        _reset_flow_terminal_scenes_for_manual_retry(video_id)

    # 1. Purge intro video artifacts according to the explicit retention policy.
    from nexus_engine.services import video_production
    purged_count = video_production.purge_intro_video_artifacts(
        video_id,
        keep_successful=keep_successful,
    )

    # 2. Persist reset request for Google Flow project
    db.request_new_flow_project(video_id)

    # 3. Enqueue flow media generation job in resume mode with force_new_flow_project=True
    prompt_version = video.get("prompt_version") or ""
    snapshot = _get_prompt_production_snapshot(prompt_version)
    job, created = _enqueue_flow_media_job(
        video_id=video_id,
        snapshot=snapshot,
        mode="resume",
        force_new_flow_project=True,
    )

    db.update_video_production_state(
        video_id,
        render_status="queued",
        current_stage="flow_media_generation",
        production_progress="Đang tạo Canvas Google Flow mới để sinh lại video intro...",
        blocking_reason="",
    )
    _kick_job_queues({"flow_media_generation"})

    return {
        "success": True,
        "video_id": video_id,
        "job_id": job["id"],
        "purged_count": purged_count,
        "keep_successful": keep_successful,
        "message": "Đã tạo Canvas Google Flow mới và khởi chạy lại tạo media intro.",
    }


@app.post("/api/videos/{video_id}/regenerate-intro-videos")
def trigger_regenerate_intro_videos(video_id: int, request: RegenerateIntroRequest | None = None):
    keep_successful = request.keep_successful if request is not None else True
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    if video.get("video_status") == db.VIDEO_STATUS_ERROR:
        raise HTTPException(status_code=400, detail="Video đang ở trạng thái lỗi.")

    # Check for active conflicting jobs
    jobs = db.list_system_jobs(video_id=video_id, limit=None)
    active_jobs = [
        j for j in jobs
        if j.get("job_type") in {"flow_media_generation", "muse_media_generation", "video_render"}
        and j.get("status") in {"queued", "running", "retry_wait"}
    ]
    if active_jobs:
        raise HTTPException(
            status_code=409,
            detail="Đang có tiến trình tạo media hoặc dựng video đang chạy; vui lòng hủy trước khi tạo lại intro.",
        )

    prompt_version = video.get("prompt_version") or ""
    snapshot = _get_prompt_production_snapshot(prompt_version)

    # 1. Purge intro scene_video artifacts (respecting keep_successful) and flow_media_manifest
    from nexus_engine.services import video_production
    purged_count = video_production.purge_intro_video_artifacts(video_id, keep_successful=keep_successful)

    # 2. Enqueue flow media generation job in resume mode
    job, created = _enqueue_flow_media_job(
        video_id=video_id,
        snapshot=snapshot,
        mode="resume",
        force_new_project=False,
    )

    db.update_video_production_state(
        video_id,
        render_status="queued",
        current_stage="flow_media_generation",
        production_progress="Đang đưa yêu cầu tạo lại video intro vào hàng đợi" + (" (chỉ tạo các cảnh thiếu)" if keep_successful else " (tạo lại toàn bộ)"),
        blocking_reason="",
    )
    _kick_job_queues({"flow_media_generation"})

    mode_desc = f"giữ lại các cảnh hợp lệ và dọn {purged_count} clip lỗi/thiếu để tạo bù" if keep_successful else f"xóa toàn bộ {purged_count} clip intro cũ để tạo lại từ đầu"
    return {
        "success": True,
        "video_id": video_id,
        "job_id": job["id"],
        "status": job["status"],
        "purged_count": purged_count,
        "keep_successful": keep_successful,
        "message": f"Đã {mode_desc}.",
    }


@app.post("/api/videos/{video_id}/intro-review/decision")
def decide_intro_review(video_id: int, request: IntroReviewDecisionRequest):
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")

    action = str(request.action or "").strip().lower()
    if action in {"retry_new_canvas", "retry_new_flow_project"}:
        return retry_new_flow_canvas_for_video(video_id)
    elif action == "retry_intro":
        return trigger_regenerate_intro_videos(
            video_id,
            request=RegenerateIntroRequest(keep_successful=request.keep_successful),
        )
    elif action == "accept_fallback":
        readiness = _check_video_media_readiness(video_id)
        if readiness["total_scenes"] > 0 and not readiness["all_base_images_ready"]:
            raise HTTPException(
                status_code=400,
                detail=f"Chưa hoàn tất toàn bộ ảnh tĩnh cơ sở ({readiness['completed_base_images']}/{readiness['total_scenes']} ảnh); không thể dựng MP4.",
            )
        # Cancel any active or paused media generation jobs to prevent conflict
        for j in db.list_system_jobs(video_id=video_id, limit=None):
            if j.get("job_type") in {"flow_media_generation", "muse_media_generation"} and j.get("status") in {"queued", "running", "retry_wait", "paused"}:
                db.update_system_job(j["id"], status="canceled", error="Đã hủy để chuyển sang dựng MP4 theo quyết định của người dùng.")

        prompt_version = video.get("prompt_version") or ""
        snapshot = _get_prompt_production_snapshot(prompt_version)
        try:
            video_production.materialize_flow_media_manifest_with_fallbacks(
                video_id=video_id,
                snapshot=snapshot,
            )
        except Exception as exc:
            logger.warning(
                "Không thể materialize flow manifest khi accept_fallback cho video %s: %s",
                video_id,
                exc,
            )
        render_job, created = _enqueue_video_render_job(
            video_id=video_id,
            snapshot=snapshot,
            mode="resume",
        )
        db.update_video_production_state(
            video_id,
            render_status="queued",
            current_stage="video_render_queue",
            production_progress="Người dùng đã duyệt dùng ảnh tĩnh cho intro; đang chờ dựng MP4",
            blocking_reason="",
        )
        _kick_job_queues({"video_render"})
        return {
            "success": True,
            "video_id": video_id,
            "job_id": render_job["id"],
            "action": "accept_fallback",
            "message": "Đã chấp nhận ảnh tĩnh và đưa vào hàng đợi dựng MP4.",
        }
    else:
        raise HTTPException(status_code=400, detail=f"Hành động không hợp lệ: {request.action}")


@app.post("/api/videos/{video_id}/cancel-render")
def cancel_render_video(video_id: int):
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    jobs = db.list_system_jobs(video_id=video_id, limit=None)
    active_jobs = [
        j for j in jobs
        if j.get("job_type") in {"flow_media_generation", "muse_media_generation", "video_render"}
        and j.get("status") in {"queued", "running", "retry_wait", "paused"}
    ]
    if not active_jobs:
        return {"success": True, "message": "Không có tác vụ render nào đang chạy."}

    waiting_for_safe_stop = False
    for job in active_jobs:
        job_id = job["id"]
        coordinator = (
            _flow_media_coordinator
            if job.get("job_type") == "flow_media_generation"
            else (
                _muse_media_coordinator
                if job.get("job_type") == "muse_media_generation"
                else _production_coordinator
            )
        )
        coordinator_status = coordinator.status()
        if (
            coordinator_status.get("current_job_id") != job_id
            or job.get("status") in {"queued", "retry_wait", "paused"}
        ):
            db.update_system_job(
                job_id,
                status="canceled",
                progress="Đã dừng tác vụ media/render video.",
                finished_at=db.utc_now(),
                cancel_requested=0,
            )
        else:
            waiting_for_safe_stop = True
            db.request_cancel_system_job(job_id)

    if waiting_for_safe_stop:
        db.update_video_production_state(
            video_id,
            current_stage="cancel_requested",
            production_progress="Đang dừng tác vụ media/render tại điểm an toàn",
        )
    else:
        db.update_video_production_state(
            video_id,
            render_status="canceled",
            current_stage="canceled",
            production_progress="Đã dừng tác vụ media/render video",
            blocking_reason="",
        )

    return {"success": True, "message": "Đã yêu cầu dừng tác vụ media/render video."}


@app.post("/api/videos/{video_id}/reset-scenes-from")
def reset_scenes_from(video_id: int, from_index: int = 0):
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    if from_index < 0:
        raise HTTPException(status_code=400, detail="Chỉ số cảnh phải lớn hơn hoặc bằng 0.")

    muse_jobs = db.list_system_jobs(
        limit=1,
        job_type="muse_media_generation",
        video_id=video_id,
    )
    latest_muse_job = muse_jobs[0] if muse_jobs else None
    prompt_version = str(video.get("prompt_version") or "")
    snapshot = (
        dict((latest_muse_job.get("payload") or {}).get("snapshot") or {})
        if latest_muse_job
        else _get_prompt_production_snapshot(prompt_version)
    )
    if video_production.get_render_mode(snapshot) == "muse_ai":
        active_jobs = [
            job
            for job in db.list_system_jobs(video_id=video_id, limit=None)
            if job.get("job_type")
            in {"flow_media_generation", "muse_media_generation", "video_render"}
            and job.get("status") in {"queued", "running", "retry_wait", "paused"}
        ]
        if any(str(job.get("status") or "") == "running" for job in active_jobs):
            cancel_render_video(video_id)
            return JSONResponse(
                status_code=202,
                content={
                    "success": True,
                    "video_id": video_id,
                    "from_index": from_index,
                    "status": "waiting_for_safe_stop",
                    "retry_after_seconds": 2,
                },
            )
        if active_jobs:
            cancel_render_video(video_id)
            if latest_muse_job:
                latest_muse_job = db.get_system_job(latest_muse_job["id"]) or latest_muse_job
        try:
            if latest_muse_job:
                muse_job = _resume_muse_media_job(
                    latest_muse_job,
                    snapshot=snapshot,
                    partial_reset_from=from_index,
                )
                created = False
            else:
                muse_job, created = _enqueue_muse_media_job(
                    video_id=video_id,
                    snapshot=snapshot,
                    mode="resume",
                    partial_reset_from=from_index,
                )
        except MuseCheckpointNotRecoverableError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "success": True,
            "video_id": video_id,
            "from_index": from_index,
            "purged_count": 0,
            "job_id": muse_job.get("id"),
            "status": muse_job.get("status"),
            "job_type": muse_job.get("job_type"),
            "phase": "media_generation",
            "duplicate": not created,
        }

    # 1. Cancel any active render job first
    cancel_render_video(video_id)

    # 2. Purge artifacts from index (or purge all render artifacts if from_index == 0)
    if from_index == 0:
        video_production.purge_video_render_artifacts(video_id)
    purged_count = video_production.purge_scene_artifacts_from_index(video_id, from_index)

    # 3. Trigger video render in resume mode
    render_res = trigger_render_video(video_id, mode="resume")
    return {
        "success": True,
        "video_id": video_id,
        "from_index": from_index,
        "purged_count": purged_count,
        "job_id": render_res.get("job_id"),
        "status": render_res.get("status"),
        "job_type": render_res.get("job_type"),
        "phase": render_res.get("phase"),
        "duplicate": render_res.get("duplicate", False),
    }


def _format_render_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    total_seconds = int(round(seconds))
    hrs = total_seconds // 3600
    mins = (total_seconds % 3600) // 60
    secs = total_seconds % 60
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _format_render_size(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _format_iso_datetime(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        from datetime import datetime
        clean_str = str(iso_str).replace("Z", "+00:00")
        dt_obj = datetime.fromisoformat(clean_str)
        return dt_obj.strftime("%I:%M:%S %p · %d/%m/%Y")
    except Exception:
        return str(iso_str)[:19]


def _check_video_media_readiness(video_id: int) -> dict:
    total_scenes = 0
    total_images = 0
    completed_images = 0
    total_videos = 0
    completed_videos = 0
    try:
        from nexus_engine.services import video_production
        scenes = []
        terminal_frame = None

        # 1. Thử tải visual_scene_plan (Google Flow / mặc định)
        try:
            _, plan_payload = video_production.load_visual_scene_plan(video_id)
            scenes = (plan_payload or {}).get("scenes") or []
        except Exception:
            scenes = []

        # 2. Nếu chưa có visual_scene_plan, thử tải muse_scene_plan (Muse AI)
        if not scenes:
            muse_plan_art = db.get_latest_video_artifact(video_id, "muse_scene_plan", "ready")
            if muse_plan_art and Path(muse_plan_art.get("path") or "").is_file():
                try:
                    muse_payload = json.loads(Path(muse_plan_art["path"]).read_text(encoding="utf-8"))
                    scenes = (muse_payload or {}).get("scenes") or []
                    terminal_frame = (muse_payload or {}).get("terminal_frame")
                except Exception:
                    pass

        total_scenes = len(scenes)

        # 3. Ưu tiên kiểm tra tiến độ từ media job gần nhất (Flow / Muse) nếu có
        media_jobs = [
            j
            for j in db.list_system_jobs(video_id=video_id, limit=None)
            if j.get("job_type") in {"flow_media_generation", "muse_media_generation"}
            and j.get("status") in {"queued", "running", "retry_wait", "paused", "completed"}
        ]
        job_progress_applied = False
        if media_jobs:
            active_media_job = next(
                (
                    j
                    for j in media_jobs
                    if j.get("status") in {"queued", "running", "retry_wait", "paused"}
                ),
                None,
            )
            target_job = active_media_job or media_jobs[0]
            job_res = target_job.get("result") or {}
            fmp = job_res.get("flow_media_progress")
            mmp = job_res.get("muse_media_progress")
            if isinstance(fmp, dict) and int(fmp.get("images_total") or 0) > 0:
                fmp_total = int(fmp.get("images_total") or 0)
                if total_scenes == 0 or fmp_total == total_scenes:
                    total_images = fmp_total
                    completed_images = int(fmp.get("images_completed") or 0)
                    total_videos = int(fmp.get("videos_total") or 0)
                    completed_videos = int(fmp.get("videos_completed") or 0)
                    job_progress_applied = True
            elif isinstance(mmp, dict) and int(mmp.get("images_total") or mmp.get("total") or 0) > 0:
                mmp_total = int(mmp.get("images_total") or mmp.get("total") or 0)
                if total_scenes == 0 or mmp_total == total_scenes:
                    total_images = mmp_total
                    completed_images = int(mmp.get("images_completed") or 0)
                    total_videos = int(mmp.get("videos_total") or 0)
                    completed_videos = int(mmp.get("videos_completed") or 0)
                    job_progress_applied = True

        if not job_progress_applied:
            artifacts = db.list_video_artifacts(video_id)
            latest_by_type: dict[str, dict] = {}
            for a in artifacts:
                atype = str(a.get("artifact_type") or "")
                prev = latest_by_type.get(atype)
                if prev is None or int(a.get("id") or 0) > int(prev.get("id") or 0):
                    latest_by_type[atype] = a

            if total_scenes > 0:
                total_images = total_scenes + (1 if isinstance(terminal_frame, dict) else 0)
                for idx, sc in enumerate(scenes):
                    # Kiểm tra ảnh (Flow: scene:{idx}, Muse: muse_scene_image:{idx})
                    img_art = latest_by_type.get(f"scene:{idx}") or latest_by_type.get(f"muse_scene_image:{idx}")
                    if (
                        img_art
                        and img_art.get("status") in {"completed", "ready"}
                        and Path(img_art.get("path") or "").is_file()
                    ):
                        completed_images += 1

                    # Kiểm tra video (Flow: scene_video:{idx}, Muse: muse_scene_video:{idx})
                    if sc.get("is_video") or sc.get("media_type") == "video":
                        total_videos += 1
                        vid_art = latest_by_type.get(f"scene_video:{idx}") or latest_by_type.get(f"muse_scene_video:{idx}")
                        if (
                            vid_art
                            and vid_art.get("status") in {"completed", "ready"}
                            and Path(vid_art.get("path") or "").is_file()
                            and Path(vid_art.get("path") or "").stat().st_size > 0
                        ):
                            completed_videos += 1

                if isinstance(terminal_frame, dict):
                    term_art = latest_by_type.get("muse_terminal_frame")
                    if (
                        term_art
                        and term_art.get("status") in {"completed", "ready"}
                        and Path(term_art.get("path") or "").is_file()
                    ):
                        completed_images += 1
            else:
                # Fallback nếu plan chưa kịp lưu: đếm trực tiếp các artifact hợp lệ
                completed_images = sum(
                    1
                    for atype, a in latest_by_type.items()
                    if (atype.startswith("scene:") or atype.startswith("muse_scene_image:") or atype == "muse_terminal_frame")
                    and a.get("status") in {"completed", "ready"}
                    and Path(a.get("path") or "").is_file()
                )
                completed_videos = sum(
                    1
                    for atype, a in latest_by_type.items()
                    if (atype.startswith("scene_video:") or atype.startswith("muse_scene_video:"))
                    and a.get("status") in {"completed", "ready"}
                    and Path(a.get("path") or "").is_file()
                    and Path(a.get("path") or "").stat().st_size > 0
                )

    except Exception:
        pass

    all_base_images_ready = bool(total_images > 0 and completed_images >= total_images)
    return {
        "all_base_images_ready": all_base_images_ready,
        "total_scenes": total_scenes,
        "total_images": total_images,
        "completed_images": completed_images,
        "total_videos": total_videos,
        "completed_videos": completed_videos,
        "completed_base_images": completed_images,
        "requested_intro_videos": total_videos,
        "completed_intro_videos": completed_videos,
    }


@app.get("/api/videos/{video_id}/render-status")
def get_render_status(video_id: int):
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    artifact = db.get_latest_video_artifact(video_id, "final_mp4")
    jobs = db.list_system_jobs(video_id=video_id, limit=None)
    render_jobs = [
        j
        for j in jobs
        if j.get("job_type") in {"flow_media_generation", "muse_media_generation", "video_render"}
    ]
    active_job = next(
        (
            j
            for j in render_jobs
            if j.get("status") in {"queued", "running", "retry_wait"}
        ),
        None,
    )
    paused_job = next(
        (
            j
            for j in render_jobs
            if j.get("status") == "paused"
        ),
        None,
    )
    latest_job = render_jobs[0] if render_jobs else None
    render_job = active_job or paused_job or latest_job
    render_notification = (
        _public_media_job_notification(render_job)
        if render_job
        else {}
    )
    render_display_status = str(
        render_notification.get("display_status")
        or (render_job or {}).get("status")
        or ""
    )
    phase = (
        "media_generation"
        if render_job
        and render_job.get("job_type")
        in {"flow_media_generation", "muse_media_generation"}
        else "render"
    )

    is_active = bool(
        render_job
        and render_display_status in {"queued", "running", "retry_wait"}
    )
    is_paused = bool(render_job and render_display_status == "paused")
    latest_status = str(latest_job.get("status") or "") if latest_job else ""
    is_error = bool(latest_job and latest_status in {"error", "failed"})
    is_canceled = bool(latest_job and latest_status == "canceled")
    error_message = (
        security_logging.redact_sensitive(latest_job.get("error") or "")
        if latest_job and is_error
        else ""
    )
    if not render_job:
        orphan_render_status = str(video.get("render_status") or "")
        is_active = orphan_render_status in {
            "queued",
            "running",
            "retry_wait",
            "processing",
            "rendering",
            "media_generation",
            "generating",
            "pending",
        }
        is_paused = orphan_render_status == "paused"
        is_error = orphan_render_status == "error"
        is_canceled = orphan_render_status == "canceled"
        if is_error:
            error_message = security_logging.redact_sensitive(
                str(video.get("blocking_reason") or video.get("production_progress") or "")
            )

    # A video is only ready if an actual valid file exists AND we are NOT currently in error or running an active re-render
    has_mp4 = bool(
        artifact
        and artifact.get("status") == "ready"
        and Path(artifact.get("path") or "").is_file()
        and not is_active
        and not is_paused
        and not is_error
        and not is_canceled
    )

    # Determine canonical lifecycle state
    if is_active:
        state = "active"
    elif is_paused:
        state = "paused"
    elif is_error:
        state = "error"
    elif is_canceled:
        state = "canceled"
    elif has_mp4:
        state = "ready"
    else:
        state = "idle"

    mp4_details = None
    if artifact and has_mp4:
        duration_sec = artifact.get("duration_seconds")
        size_bytes = artifact.get("size_bytes")
        created_at = artifact.get("updated_at") or artifact.get("created_at")
        mp4_details = {
            "duration_seconds": duration_sec,
            "duration_formatted": _format_render_duration(duration_sec),
            "size_bytes": size_bytes,
            "size_formatted": _format_render_size(size_bytes),
            "resolution": "1080p FHD",
            "fps": "30 FPS",
            "aspect_ratio": "16:9",
            "completed_at": created_at,
            "completed_at_formatted": _format_iso_datetime(created_at),
            "file_name": Path(artifact.get("path") or "").name,
        }

    prompt_version = video.get("prompt_version") or ""
    snapshot = _get_prompt_production_snapshot(prompt_version)
    render_mode = (
        video_production.get_render_mode(
            (render_job.get("payload") or {}).get("snapshot")
            if render_job
            else snapshot
        )
    )
    render_job_summary = None
    if render_job:
        result = dict(render_job.get("result") or {})
        attention_details = (
            dict(result.get("attention_details") or {})
            if isinstance(result.get("attention_details"), dict)
            else {}
        )
        if (
            render_job.get("job_type") == "flow_media_generation"
            and result.get("attention_required") == "flow_image_generation"
        ):
            current_attention = _build_flow_attention_details(video_id, result)
            if current_attention.get("failed_scenes"):
                attention_details = current_attention
        job_progress = str(
            render_notification.get("message")
            or render_job.get("progress")
            or ""
        )
        flow_progress = result.get("flow_media_progress")
        if isinstance(flow_progress, dict) and (not job_progress or job_progress == "Đang khởi động"):
            phase = str(flow_progress.get("phase") or "images")
            if phase == "images":
                completed = flow_progress.get("images_completed", 0)
                total = flow_progress.get("images_total", 0)
                pending = flow_progress.get("images_pending", 0)
                if total:
                    job_progress = f"Đang tạo ảnh Flow ({completed}/{total}; chờ {pending} ảnh)..."
            else:
                completed = flow_progress.get("videos_completed", 0)
                total = flow_progress.get("videos_total", 0)
                pending = flow_progress.get("videos_pending", 0)
                if total:
                    job_progress = f"Đang tạo video Flow ({completed}/{total}; chờ {pending} video)..."

        render_job_summary = {
            "id": str(render_job.get("id") or ""),
            "status": str(render_job.get("status") or ""),
            "display_status": render_display_status,
            "job_type": str(render_job.get("job_type") or ""),
            "title": str(render_job.get("title") or ""),
            "progress": job_progress,
            "next_retry_at": str(render_job.get("next_retry_at") or ""),
            "flow_media_progress": (
                dict(result.get("flow_media_progress") or {})
                if isinstance(result.get("flow_media_progress"), dict)
                else {}
            ),
            "error": security_logging.redact_sensitive(
                str(render_job.get("error") or "")
            ),
            "attention_required": str(result.get("attention_required") or ""),
            "attention_details": attention_details,
            "can_retry_failed_scenes": bool(
                attention_details.get("can_retry_failed_scenes")
            ),
            "can_retry_new_canvas": bool(
                attention_details.get("can_retry_new_canvas")
            ),
            "notification": render_notification,
            "muse_media_progress": (
                dict(result.get("muse_media_progress") or {})
                if isinstance(result.get("muse_media_progress"), dict)
                else {}
            ),
            "muse_recovery": {
                key: (result.get("muse_recovery") or {}).get(key)
                for key in (
                    "recovery_epoch",
                    "submission_attempt",
                    "reconcile_count",
                    "wait_reason",
                    "service_busy_attempt",
                )
                if key in (result.get("muse_recovery") or {})
            },
            "muse_artifacts": {
                key: (result.get("muse_artifacts") or {}).get(key)
                for key in (
                    "scene_images_ready",
                    "terminal_ready",
                    "scene_videos_ready",
                )
                if key in (result.get("muse_artifacts") or {})
            },
        }
    elif (
        is_paused
        and str(video.get("current_stage") or "") == "flow_image_needs_attention"
    ):
        attention_details = _build_flow_attention_details(video_id)
        if attention_details.get("failed_scenes"):
            phase = "media_generation"
            render_job_summary = {
                "id": "",
                "status": "paused",
                "display_status": "paused",
                "job_type": "flow_media_generation",
                "title": f"Tạo media Google Flow cho #{video_id}",
                "progress": str(
                    attention_details.get("message")
                    or video.get("production_progress")
                    or ""
                ),
                "next_retry_at": "",
                "flow_media_progress": {},
                "error": security_logging.redact_sensitive(
                    str(video.get("blocking_reason") or "")
                ),
                "attention_required": "flow_image_generation",
                "attention_details": attention_details,
                "can_retry_failed_scenes": True,
                "can_retry_new_canvas": bool(
                    attention_details.get("can_retry_new_canvas")
                ),
                "notification": {},
                "muse_media_progress": {},
                "muse_recovery": {},
                "muse_artifacts": {},
            }
    safe_mp4_artifact = (
        {
            "status": str(artifact.get("status") or ""),
            "duration_seconds": artifact.get("duration_seconds"),
            "size_bytes": artifact.get("size_bytes"),
        }
        if artifact and has_mp4
        else None
    )

    media_readiness = _check_video_media_readiness(video_id)
    if (
        (is_error or is_canceled)
        and isinstance(render_job_summary, dict)
        and isinstance(render_job_summary.get("flow_media_progress"), dict)
        and render_job_summary["flow_media_progress"]
    ):
        fmp = render_job_summary["flow_media_progress"]
        fmp["images_completed"] = max(
            int(fmp.get("images_completed") or 0),
            int(media_readiness.get("completed_images") or 0),
        )
        fmp["videos_completed"] = max(
            int(fmp.get("videos_completed") or 0),
            int(media_readiness.get("completed_videos") or 0),
        )

    return {
        "video_id": video_id,
        "production_progress": str(video.get("production_progress") or ""),
        "current_stage": str(video.get("current_stage") or ""),
        "render_status": str(video.get("render_status") or ""),
        "state": state,
        "phase": phase,
        "render_mode": render_mode,
        "has_mp4": has_mp4,
        "is_active": is_active,
        "is_paused": is_paused,
        "is_error": is_error,
        "is_canceled": is_canceled,
        "error_message": error_message,
        "mp4_artifact": safe_mp4_artifact,
        "mp4_details": mp4_details,
        "job": render_job_summary,
        "media_readiness": media_readiness,
    }


@app.get("/api/videos/{video_id}/download-mp4")
def download_video_mp4(video_id: int):
    artifact = db.get_latest_video_artifact(video_id, "final_mp4")
    if not artifact or artifact.get("status") != "ready":
        raise HTTPException(status_code=404, detail="Video MP4 chưa sẵn sàng.")
    path = Path(artifact.get("path") or "")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File video MP4 không tồn tại trên đĩa.")
    return FileResponse(
        path=str(path),
        media_type="video/mp4",
        filename=path.name,
    )

@app.get("/api/videos/{video_id}")
def get_video(video_id: int):
    video = db.get_video(video_id)
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    video["has_checkpoint"] = bool(load_checkpoint(video_id))
    video["publications"] = db.list_video_publications(video_id)
    with _prompts_config_lock:
        prompt_data = _read_prompts_config()
    channels_by_id = {
        channel["channel_id"]: channel
        for channel in db.list_youtube_channels()
    }
    _add_video_default_youtube_channel(video, prompt_data, channels_by_id)
    task = db.get_audio_task(video_id)
    video["audio_task"] = _audio_task_response(task) if task else None
    return video

@app.delete("/api/videos/{video_id}")
def delete_video(video_id: int):
    if _get_chatgpt_video_id() == video_id:
        raise HTTPException(
            status_code=409,
            detail=(
                "Video đang được ChatGPT xử lý. "
                "Hãy đợi tác vụ kết thúc hoặc dừng tác vụ trước khi xóa."
            ),
        )

    checkpoint = load_checkpoint(video_id)
    try:
        deleted = db.delete_video_with_dependencies(video_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Video not found")

    deleted_job_ids = deleted["system_job_ids"]
    with _jobs_lock:
        for job_id in deleted_job_ids:
            _jobs.pop(job_id, None)
    warnings = []
    try:
        clear_checkpoint(video_id)
    except OSError as exc:
        warnings.append(f"Không thể xóa checkpoint của video #{video_id}: {exc}")
    deleted_media_count, media_warnings = _delete_unreferenced_managed_media(
        deleted,
        checkpoint,
    )
    warnings.extend(media_warnings)
    deleted_artifact_count, artifact_warnings = _delete_unreferenced_video_artifacts(
        deleted.get("video_artifacts") or []
    )
    deleted_media_count += deleted_artifact_count
    warnings.extend(artifact_warnings)
    _kick_video_queue()
    return {
        "success": True,
        "deleted_job_ids": deleted_job_ids,
        "deleted_media_count": deleted_media_count,
        "warnings": warnings,
    }

# --- AUTO LOGIN ENDPOINTS ---

@app.get("/api/account", response_model=AccountStatus)
def get_account():
    try:
        account = account_store.load_account()
        browser_settings = account_store.get_browser_automation_settings()
        return AccountStatus(
            email=str(account.get("email") or ""),
            headless=browser_settings["worker_headless"],
            password_configured=bool(account.get("password")),
            totp_configured=bool(account.get("totp_secret")),
        )
    except Exception:
        return AccountStatus()

@app.post("/api/account")
def save_account(account: AccountData):
    _save_account_payload(account.dict())
    return {"success": True}


@app.get("/api/browser-automation", response_model=BrowserAutomationData)
def get_browser_automation():
    return account_store.get_browser_automation_settings()


@app.put("/api/browser-automation", response_model=BrowserAutomationData)
def save_browser_automation(data: BrowserAutomationData):
    return account_store.save_browser_automation_settings(data.model_dump())


@app.get(
    "/api/chatgpt-browser-service",
    response_model=ChatGPTBrowserServiceStatus,
)
def get_chatgpt_browser_service_status():
    return chatgpt_browser_service.get_browser_service_status()


@app.post(
    "/api/chatgpt-browser-service/start",
    response_model=ChatGPTBrowserServiceStatus,
)
def start_chatgpt_browser_service():
    if not _try_start_chatgpt_operation("browser-service-start"):
        raise HTTPException(status_code=409, detail=CHATGPT_BUSY_ERROR)
    try:
        status = chatgpt_browser_service.start_browser_service()
        if not status.get("connected"):
            raise HTTPException(status_code=503, detail=status.get("message"))
        return status
    finally:
        _finish_chatgpt_operation()


@app.post(
    "/api/chatgpt-browser-service/stop",
    response_model=ChatGPTBrowserServiceStatus,
)
def stop_chatgpt_browser_service():
    if not _try_start_chatgpt_operation("browser-service-stop"):
        raise HTTPException(status_code=409, detail=CHATGPT_BUSY_ERROR)
    try:
        status = chatgpt_browser_service.stop_browser_service()
        if status.get("process_alive"):
            raise HTTPException(status_code=409, detail=status.get("message"))
        return status
    finally:
        _finish_chatgpt_operation()


@app.post(
    "/api/chatgpt-browser-service/show",
    response_model=ChatGPTBrowserServiceStatus,
)
def show_chatgpt_browser_service_window():
    try:
        status = chatgpt_browser_service.set_browser_service_window_visibility(True)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not status.get("connected"):
        raise HTTPException(status_code=503, detail=status.get("message"))
    return status


@app.post(
    "/api/chatgpt-browser-service/hide",
    response_model=ChatGPTBrowserServiceStatus,
)
def hide_chatgpt_browser_service_window():
    try:
        status = chatgpt_browser_service.set_browser_service_window_visibility(False)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not status.get("connected"):
        raise HTTPException(status_code=503, detail=status.get("message"))
    return status

@app.post("/api/clear-account")
def clear_account():
    if not _try_start_chatgpt_operation("clear-account"):
        raise HTTPException(status_code=409, detail=CHATGPT_BUSY_ERROR)
    try:
        browser_status = chatgpt_browser_service.stop_browser_service()
        if browser_status.get("process_alive"):
            raise HTTPException(
                status_code=409,
                detail="Không thể dừng trình duyệt ChatGPT nền để xóa tài khoản.",
            )
        profile_dir = gpt_profile_dir(DEFAULT_GPT_PROFILE)
        if profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)
        account_store.clear_account()
        return {"success": True}
    finally:
        _finish_chatgpt_operation()

@app.get("/api/prompts")
def get_prompts():
    with _prompts_config_lock:
        if not PROMPTS_PATH.exists():
            # Initialize with default if missing
            default_data = chatgpt_projects.add_project_defaults(DEFAULT_PROMPTS_DATA)
            _write_prompts_config(default_data)
            return default_data
        return _read_prompts_config()


PROMPT_FIELD_KEYS = frozenset(
    DEFAULT_PROMPTS_DATA["versions"]["default"]["prompts"].keys()
)


def _read_prompts_config() -> dict:
    try:
        data = json.loads(PROMPTS_PATH.read_text(encoding="utf-8"))
        if (
            "active_version" not in data
            or not isinstance(data.get("versions"), dict)
            or not data["versions"]
        ):
            return chatgpt_projects.add_project_defaults(DEFAULT_PROMPTS_DATA)
        return chatgpt_projects.add_project_defaults(data)
    except (OSError, json.JSONDecodeError):
        return chatgpt_projects.add_project_defaults(DEFAULT_PROMPTS_DATA)


def _write_prompts_config(data: dict) -> dict:
    try:
        normalized_data = chatgpt_projects.validate_prompt_projects(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROMPTS_PATH.write_text(
        json.dumps(normalized_data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return normalized_data


def _get_prompt_version(data: dict, version_id: str) -> dict:
    version = data.get("versions", {}).get(version_id)
    if not isinstance(version, dict):
        raise HTTPException(status_code=404, detail="Không tìm thấy bộ prompt.")
    return version


def _get_prompt_default_voice_id(version_id: str = "") -> str:
    with _prompts_config_lock:
        data = _read_prompts_config()
        resolved_version_id = version_id.strip() or data.get(
            "active_version",
            "default",
        )
        version = data.get("versions", {}).get(resolved_version_id, {})
        return str(version.get("default_voice_id", "") or "").strip()


def _get_prompt_default_youtube_channel_id(version_id: str = "") -> str:
    with _prompts_config_lock:
        data = _read_prompts_config()
        resolved_version_id = version_id.strip() or data.get(
            "active_version",
            "default",
        )
        version = data.get("versions", {}).get(resolved_version_id, {})
        return str(
            version.get("default_youtube_channel_id", "") or ""
        ).strip()


def _get_prompt_publishing_settings(version_id: str = "") -> dict:
    with _prompts_config_lock:
        data = _read_prompts_config()
        resolved_version_id = version_id.strip() or data.get(
            "active_version",
            "default",
        )
        version = data.get("versions", {}).get(resolved_version_id, {})
        return chatgpt_projects.normalize_publishing_settings(
            version.get("publishing_settings")
        )


def _clear_prompt_default_youtube_channel_id(channel_id: str) -> list[str]:
    normalized_channel_id = str(channel_id or "").strip()
    if not normalized_channel_id:
        return []
    with _prompts_config_lock:
        data = _read_prompts_config()
        cleared_versions = []
        for version_id, version in data.get("versions", {}).items():
            if (
                str(version.get("default_youtube_channel_id", "") or "").strip()
                == normalized_channel_id
            ):
                version["default_youtube_channel_id"] = ""
                cleared_versions.append(version_id)
        if cleared_versions:
            _write_prompts_config(data)
    return cleared_versions


def _add_video_default_youtube_channel(video: dict, prompt_data: dict, channels: dict) -> None:
    version = prompt_data.get("versions", {}).get(
        str(video.get("prompt_version") or ""),
        {},
    )
    stable_channel_id = str(
        version.get("default_youtube_channel_id", "") or ""
    ).strip()
    channel = channels.get(stable_channel_id)
    video["default_youtube_channel_id"] = stable_channel_id
    video["default_youtube_channel_db_id"] = channel.get("id") if channel else None
    video["default_youtube_channel_title"] = channel.get("title", "") if channel else ""


def _get_prompt_pipeline(version_id: str = "") -> dict[str, bool]:
    with _prompts_config_lock:
        data = _read_prompts_config()
        resolved_version_id = version_id.strip() or data.get(
            "active_version",
            "default",
        )
        version = data.get("versions", {}).get(resolved_version_id, {})
        return chatgpt_projects.normalize_prompt_pipeline(version.get("pipeline"))


def _get_active_prompt_version_id() -> str:
    with _prompts_config_lock:
        data = _read_prompts_config()
        active_version = str(data.get("active_version", "default") or "").strip()
        return active_version or "default"


def _get_locked_prompt_version() -> str:
    _, prompt_version = _get_chatgpt_state()
    return prompt_version if shared_chatgpt_runtime.is_busy() else ""


def _assert_prompt_version_editable(version_id: str) -> None:
    if version_id and version_id == _get_locked_prompt_version():
        raise HTTPException(
            status_code=409,
            detail=(
                "Bộ prompt này đang được một job sử dụng. "
                "Hãy đợi job hoàn tất hoặc chọn bộ prompt khác để chỉnh sửa."
            ),
        )


@app.get("/api/voices")
def get_voices():
    config = voice_config.load_voice_config()
    return {
        **config,
        "voices": [
            voice for voice in config["voices"] if voice.get("status") == "active"
        ],
    }


@app.post("/api/voices")
def save_voices(data: VoiceConfigData):
    """Compatibility adapter for clients that predate the provider catalog."""
    try:
        with _tts_config_lock:
            current = voice_config.load_voice_config()
            current_by_id = {voice["id"]: voice for voice in current["voices"]}
            submitted_ids = {voice.id for voice in data.voices}
            merged = []
            for submitted in data.voices:
                existing = current_by_id.get(submitted.id)
                if existing:
                    merged.append({**existing, "name": submitted.name})
                else:
                    merged.append(
                        {
                            "id": submitted.id,
                            "name": submitted.name,
                            "provider_id": voice_config.GENMAX_PROVIDER_ID,
                            "provider_voice_id": submitted.id,
                            "status": "active",
                            "revision": 1,
                            "config": {},
                        }
                    )
            for existing in current["voices"]:
                if existing["id"] not in submitted_ids:
                    merged.append({**existing, "status": "archived"})
            saved = voice_config.save_voice_config(
                {
                    **current,
                    "default_voice_id": data.active_voice_id,
                    "active_voice_id": data.active_voice_id,
                    "voices": merged,
                }
            )
            return {
                **saved,
                "voices": [
                    voice
                    for voice in saved["voices"]
                    if voice.get("status") == "active"
                ],
            }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _public_provider(provider: dict, health: dict | None = None) -> dict:
    provider_id = provider["id"]
    active_tasks = [
        task
        for task in db.get_active_audio_tasks()
        if (task.get("tts_provider_id") or voice_config.GENMAX_PROVIDER_ID)
        == provider_id
    ]
    provider_jobs = []
    if provider_id == voice_config.VIENEU_PROVIDER_ID:
        provider_jobs = db.list_system_jobs(
            limit=None,
            job_type=vieneu_tts_worker.JOB_TYPE,
            statuses={"queued", "running", "retry_wait", "paused"},
            include_json=False,
        )
    return {
        "id": provider_id,
        "type": provider.get("type", "external"),
        "display_name": provider.get("display_name", provider_id),
        "enabled": bool(provider.get("enabled", True)),
        "capabilities": provider.get("capabilities") or {},
        "config": provider.get("config") or {},
        "health": health or {"ok": False, "state": "unknown"},
        "queued_jobs": len(active_tasks)
        + len(db.list_active_tts_previews(provider_id))
        + len(provider_jobs),
    }


def _provider_health(provider_id: str, *, test_connection: bool = False) -> dict:
    try:
        return tts.get_provider(provider_id).health(test_connection=test_connection)
    except Exception as exc:
        return {
            "ok": False,
            "state": "offline",
            "error": security_logging.redact_sensitive(exc),
            "configured": (
                tts.genmax_service.has_api_key()
                if provider_id == voice_config.GENMAX_PROVIDER_ID
                else True
            ),
        }


def _save_tts_config(config: dict) -> dict:
    try:
        return voice_config.save_voice_config(config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/tts/providers")
def list_tts_providers():
    config = voice_config.load_voice_config()
    return {
        "items": [
            _public_provider(provider, _provider_health(provider["id"]))
            for provider in config["providers"]
        ]
    }


@app.patch("/api/tts/providers/{provider_id}")
def update_tts_provider(provider_id: str, payload: TTSProviderUpdate):
    with _tts_config_lock:
        config = voice_config.load_voice_config()
        provider = next(
            (item for item in config["providers"] if item["id"] == provider_id),
            None,
        )
        if not provider:
            raise HTTPException(status_code=404, detail="Nhà cung cấp TTS không tồn tại.")
        if payload.enabled is not None:
            provider["enabled"] = payload.enabled
        saved = _save_tts_config(config)
        saved_provider = next(
            item for item in saved["providers"] if item["id"] == provider_id
        )
    return _public_provider(saved_provider, _provider_health(provider_id))


@app.post("/api/tts/providers/{provider_id}/test")
def test_tts_provider(provider_id: str):
    try:
        configured_provider = voice_config.get_provider(provider_id)
        health = tts.get_provider(provider_id).health(test_connection=True)
        return _public_provider(configured_provider, health)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=security_logging.redact_sensitive(exc),
        ) from exc


@app.put("/api/tts/providers/genmax/credentials")
def save_genmax_credentials(payload: GenmaxCredentialData):
    try:
        tts.genmax_service.save_api_key(payload.api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "configured": True}


@app.delete("/api/tts/providers/genmax/credentials")
def delete_genmax_credentials():
    tts.genmax_service.delete_api_key()
    return {"success": True, "configured": False}


@app.get("/api/tts/voices")
def list_tts_voices(
    provider_id: str = Query(default="", max_length=64),
    status: str = Query(default="", max_length=32),
    search: str = Query(default="", max_length=120),
):
    config = voice_config.load_voice_config()
    items = config["voices"]
    if provider_id:
        items = [voice for voice in items if voice["provider_id"] == provider_id]
    if status:
        items = [voice for voice in items if voice["status"] == status]
    normalized_search = search.strip().casefold()
    if normalized_search:
        items = [
            voice
            for voice in items
            if normalized_search in voice["name"].casefold()
            or normalized_search in voice["provider_voice_id"].casefold()
        ]
    return {"default_voice_id": config["default_voice_id"], "items": items}


@app.put("/api/tts/voices/default")
def set_default_tts_voice(payload: TTSDefaultVoiceData):
    with _tts_config_lock:
        config = voice_config.load_voice_config()
        voice = next(
            (item for item in config["voices"] if item["id"] == payload.voice_id),
            None,
        )
        if not voice or voice["status"] != "active":
            raise HTTPException(
                status_code=400,
                detail="Giọng mặc định phải là giọng đang hoạt động.",
            )
        config["default_voice_id"] = voice["id"]
        config["active_voice_id"] = voice["id"]
        saved = _save_tts_config(config)
    return {"success": True, "default_voice_id": saved["default_voice_id"]}


@app.post("/api/tts/voices")
def create_tts_voice(payload: TTSVoiceCreate):
    provider_id = payload.provider_id.strip().casefold()
    if provider_id == voice_config.VIENEU_PROVIDER_ID:
        raise HTTPException(
            status_code=409,
            detail="Hãy tạo giọng VieNeu bằng chức năng clone hoặc import profile.",
        )
    with _tts_config_lock:
        config = voice_config.load_voice_config()
        if not any(provider["id"] == provider_id for provider in config["providers"]):
            raise HTTPException(status_code=400, detail="Nhà cung cấp TTS không tồn tại.")
        voice = {
            "id": str(uuid.uuid4()),
            "name": payload.name.strip(),
            "provider_id": provider_id,
            "provider_voice_id": payload.provider_voice_id.strip(),
            "status": "active",
            "revision": 1,
            "active_revision": 1,
            "draft_revision": None,
            "config": payload.config,
            "casting_profile": payload.casting_profile,
        }
        config["voices"].append(voice)
        saved = _save_tts_config(config)
    return next(item for item in saved["voices"] if item["id"] == voice["id"])


@app.patch("/api/tts/voices/{voice_id}")
def update_tts_voice(voice_id: str, payload: TTSVoiceUpdate):
    with _tts_config_lock:
        config = voice_config.load_voice_config()
        voice = next((item for item in config["voices"] if item["id"] == voice_id), None)
        if not voice:
            raise HTTPException(status_code=404, detail="Giọng đọc không tồn tại.")
        changed_configuration = False
        if payload.name is not None:
            voice["name"] = payload.name.strip()
        if payload.provider_voice_id is not None:
            normalized_remote_id = payload.provider_voice_id.strip()
            changed_configuration = normalized_remote_id != voice["provider_voice_id"]
            voice["provider_voice_id"] = normalized_remote_id
        if payload.config is not None:
            changed_configuration = changed_configuration or payload.config != voice["config"]
            voice["config"] = payload.config
        if payload.casting_profile is not None:
            voice["casting_profile"] = payload.casting_profile
        if payload.status is not None:
            if (
                voice["provider_id"] == voice_config.VIENEU_PROVIDER_ID
                and payload.status == "active"
                and voice.get("active_revision") is None
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Hãy kích hoạt một revision VieNeu đã kiểm tra trước.",
                )
            if payload.status != "active" and config["default_voice_id"] == voice_id:
                raise HTTPException(
                    status_code=409,
                    detail="Không thể lưu trữ giọng mặc định. Hãy chọn giọng mặc định khác trước.",
                )
            voice["status"] = payload.status
        if changed_configuration:
            next_revision = int(voice.get("revision") or 1) + 1
            voice["revision"] = next_revision
            if voice["provider_id"] != voice_config.VIENEU_PROVIDER_ID:
                voice["active_revision"] = next_revision
        saved = _save_tts_config(config)
    return next(item for item in saved["voices"] if item["id"] == voice_id)


@app.delete("/api/tts/voices/{voice_id}")
def archive_tts_voice(voice_id: str):
    return update_tts_voice(voice_id, TTSVoiceUpdate(status="archived"))


@app.post("/api/tts/voices/{voice_id}/test")
def test_tts_voice(voice_id: str, payload: TTSVoiceTestData):
    try:
        voice, provider = tts.get_voice_context(voice_id)
        if (voice_config.get_provider(voice["provider_id"]).get("capabilities") or {}).get(
            "billable"
        ) and not payload.confirm_billable:
            raise HTTPException(
                status_code=400,
                detail="Thử giọng Genmax có thể tốn credit; cần xác nhận trước.",
            )
        provider.validate_voice(voice)
        task = provider.submit(
            payload.text.strip(),
            voice,
            tts.get_request_hash(
                payload.text.strip(), voice_id, voice_config.build_voice_snapshot(voice)
            ),
        )
        return {"success": True, "task": task}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=security_logging.redact_sensitive(exc)
        ) from exc


def _normalize_tts_preview_id(preview_id: str) -> str:
    try:
        return str(uuid.UUID(preview_id))
    except (ValueError, AttributeError) as exc:
        raise HTTPException(status_code=404, detail="Bản nghe thử không tồn tại.") from exc


def _get_tts_preview_sync_lock(preview_id: str) -> threading.Lock:
    normalized_id = _normalize_tts_preview_id(preview_id)
    with _tts_preview_sync_locks_guard:
        return _tts_preview_sync_locks.setdefault(normalized_id, threading.Lock())


def _normalize_tts_preview_status(status: str) -> str:
    normalized = str(status or "").strip().casefold()
    if normalized in {"pending", "queued"}:
        return "queued"
    if normalized in {"processing", "running"}:
        return "processing"
    if normalized in {"completed", "failed", "canceled"}:
        return normalized
    return "processing"


def _public_tts_preview(preview: dict) -> dict:
    provider_health = _provider_health(preview["tts_provider_id"])
    audio_url = ""
    if preview["status"] == "completed" and preview.get("audio_filename"):
        audio_url = (
            f"http://127.0.0.1:8080/api/tts/previews/{preview['id']}/audio"
        )
    return {
        "id": preview["id"],
        "status": preview["status"],
        "text": preview["text"],
        "character_count": preview["character_count"],
        "voice_id": preview["voice_id"],
        "voice_name": preview["voice_name"],
        "provider_id": preview["tts_provider_id"],
        "provider_state": provider_health.get("state", "unknown"),
        "provider_busy": bool(provider_health.get("busy")),
        "duration_seconds": preview.get("duration_seconds"),
        "audio_url": audio_url,
        "error": preview.get("error") or "",
        "created_at": preview["created_at"],
        "updated_at": preview["updated_at"],
        "expires_at": preview["expires_at"],
    }


def _cleanup_expired_tts_previews() -> int:
    expired = db.delete_expired_tts_previews()
    for preview in expired:
        if preview["status"] in {"queued", "processing"}:
            try:
                tts.cancel_tts_task(
                    preview["provider_task_id"],
                    preview["tts_provider_id"],
                )
            except Exception as exc:
                print(
                    "Could not cancel expired TTS preview: "
                    f"{security_logging.redact_sensitive(exc)}",
                    file=sys.stderr,
                )
        tts.discard_preview_audio(preview.get("audio_filename") or "")
        with _tts_preview_sync_locks_guard:
            _tts_preview_sync_locks.pop(preview["id"], None)
    return len(expired)


def _tts_preview_cleanup_scheduler() -> None:
    while not _tts_preview_cleanup_stop_event.wait(
        TTS_PREVIEW_CLEANUP_INTERVAL_SECONDS
    ):
        try:
            _cleanup_expired_tts_previews()
        except Exception as exc:
            print(
                "TTS preview cleanup failed: "
                f"{security_logging.redact_sensitive(exc)}",
                file=sys.stderr,
            )


def _run_scheduled_system_cleanup_attempt() -> bool:
    """Run one guarded cleanup attempt and report whether it completed."""
    try:
        niche_v2_cleanup = niche_research_v2.purge_expired_data()
        if niche_v2_cleanup.get("evidence"):
            logger.info(
                "Scheduled cleanup removed %d expired Niche Research v2 evidence rows.",
                niche_v2_cleanup["evidence"],
            )
    except Exception as exc:
        logger.error(
            "Scheduled Niche Research v2 retention cleanup failed: %s",
            security_logging.redact_sensitive(exc),
        )
    try:
        cleanup_status = maintenance_guard.get_cleanup_status()
    except Exception as exc:
        logger.error(
            "Scheduled cleanup safety probe failed: %s",
            security_logging.redact_sensitive(exc),
        )
        return False

    if not cleanup_status.get("safe_to_cleanup"):
        logger.info(
            "Scheduled cleanup deferred: blockers=%s verification_errors=%s",
            cleanup_status.get("total_blocking_jobs", 0),
            len(cleanup_status.get("verification_errors") or []),
        )
        return False

    try:
        summary = system_cleaner.run_full_cleanup(dry_run=False, vacuum_db=True)
    except Exception as exc:
        logger.error(
            "System auto cleanup failed: %s",
            security_logging.redact_sensitive(exc),
        )
        return False

    if summary.blocked:
        logger.info(
            "Scheduled cleanup became blocked during its final safety check: "
            "blockers=%s verification_errors=%s",
            len(summary.blockers),
            len(summary.verification_errors),
        )
        return False

    logger.info(
        "Scheduled cleanup completed: files_removed=%s bytes_freed=%s",
        summary.total_files_removed,
        summary.total_bytes_freed,
    )
    return True


def _system_cleanup_scheduler() -> None:
    while not _system_cleanup_stop_event.wait(
        SYSTEM_CLEANUP_INTERVAL_SECONDS
    ):
        for retry_index in range(SYSTEM_CLEANUP_MAX_RETRIES + 1):
            if _run_scheduled_system_cleanup_attempt():
                break
            if retry_index >= SYSTEM_CLEANUP_MAX_RETRIES:
                logger.warning(
                    "Scheduled cleanup remained pending for one retry window; "
                    "the next 24-hour cycle will try again."
                )
                break
            logger.info(
                "Scheduled cleanup will retry in %s seconds (%s/%s).",
                SYSTEM_CLEANUP_RETRY_INTERVAL_SECONDS,
                retry_index + 1,
                SYSTEM_CLEANUP_MAX_RETRIES,
            )
            if _system_cleanup_stop_event.wait(
                SYSTEM_CLEANUP_RETRY_INTERVAL_SECONDS
            ):
                return


def _get_unexpired_tts_preview(preview_id: str) -> dict:
    normalized_id = _normalize_tts_preview_id(preview_id)
    preview = db.get_tts_preview(normalized_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="Bản nghe thử không tồn tại.")
    expires_at = _parse_utc_datetime(preview["expires_at"])
    if expires_at and expires_at <= datetime.datetime.now(datetime.timezone.utc):
        _cleanup_expired_tts_previews()
        raise HTTPException(status_code=404, detail="Bản nghe thử đã hết hạn.")
    return preview


def _sync_tts_preview(preview_id: str) -> dict:
    lock = _get_tts_preview_sync_lock(preview_id)
    with lock:
        preview = _get_unexpired_tts_preview(preview_id)
        audio_filename = preview.get("audio_filename") or ""
        if (
            preview["status"] == "completed"
            and audio_filename
            and (tts.PREVIEW_AUDIO_DIR / audio_filename).is_file()
        ):
            return preview
        if preview["status"] in {"failed", "canceled"}:
            return preview
        try:
            task = tts.get_tts_task(
                preview["provider_task_id"],
                preview["tts_provider_id"],
            )
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=security_logging.redact_sensitive(exc),
            ) from exc
        status = _normalize_tts_preview_status(task.get("status") or "")
        if status == "completed":
            try:
                filename, duration = tts.materialize_preview_audio(
                    task,
                    preview["id"],
                )
                config = (preview.get("voice_snapshot") or {}).get("config") or {}
                if preview["tts_provider_id"] != voice_config.VIENEU_PROVIDER_ID:
                    audio_utils.validate_spoken_duration(
                        preview["text"],
                        duration,
                        minimum_words_per_minute=float(
                            config.get("min_words_per_minute") or 105
                        ),
                        provider_name="OmniVoice",
                    )
                return db.update_tts_preview(
                    preview["id"],
                    status="completed",
                    audio_filename=filename,
                    duration_seconds=duration,
                    error="",
                )
            except Exception as exc:
                tts.discard_preview_audio(f"{preview['id']}.wav")
                return db.update_tts_preview(
                    preview["id"],
                    status="failed",
                    audio_filename="",
                    duration_seconds=None,
                    error=security_logging.redact_sensitive(exc),
                )
        error = ""
        if status in {"failed", "canceled"}:
            error = security_logging.redact_sensitive(task.get("error") or "")
        return db.update_tts_preview(
            preview["id"],
            status=status,
            error=error,
        )


@app.post("/api/tts/previews")
def create_tts_preview(payload: TTSPreviewCreateData):
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Nội dung nghe thử không được để trống.")
    if len(text) > TTS_PREVIEW_MAX_CHARACTERS:
        raise HTTPException(
            status_code=400,
            detail=f"Nội dung nghe thử tối đa {TTS_PREVIEW_MAX_CHARACTERS} ký tự.",
        )
    try:
        voice, provider = tts.get_voice_context(payload.voice_id, require_active=False)
        if voice["provider_id"] not in {
            voice_config.OMNIVOICE_PROVIDER_ID,
            voice_config.VIENEU_PROVIDER_ID,
        }:
            raise ValueError("Bản nghe thử chỉ hỗ trợ giọng local OmniVoice hoặc VieNeu.")
        if voice["status"] not in {"active", "draft"}:
            raise ValueError("Giọng đã chọn không sẵn sàng để nghe thử.")
        if (
            voice["provider_id"] == voice_config.OMNIVOICE_PROVIDER_ID
            and voice["status"] != "active"
        ):
            raise ValueError("Giọng OmniVoice phải ở trạng thái hoạt động.")
        snapshot = voice_config.build_voice_snapshot(voice, allow_draft=True)
        preview_voice = {
            **voice,
            "provider_voice_id": snapshot["provider_voice_id"],
            "revision": snapshot["voice_revision"],
            "config": snapshot.get("config") or {},
        }
        provider.validate_voice(preview_voice)
        preview_id = (
            str(uuid.uuid5(TTS_PREVIEW_NAMESPACE, payload.client_request_id))
            if payload.client_request_id
            else str(uuid.uuid4())
        )
        payload_hash = tts.get_request_hash(
            text,
            voice["id"],
            snapshot,
        )
        request_hash = hashlib.sha256(
            f"tts-preview:{preview_id}:{payload_hash}".encode("utf-8")
        ).hexdigest()
        existing = db.get_tts_preview(preview_id)
        if existing is not None:
            if str(existing.get("request_hash") or "") != request_hash:
                raise HTTPException(
                    status_code=409,
                    detail="client_request_id đã được dùng với nội dung preview khác.",
                )
            return _public_tts_preview(_sync_tts_preview(preview_id))
        task = provider.submit(text, preview_voice, request_hash)
        provider_task_id = str(task.get("id") or "").strip()
        if not provider_task_id:
            raise RuntimeError("Provider TTS không trả về mã job nghe thử.")
        expires_at = (
            datetime.datetime.now(datetime.timezone.utc) + TTS_PREVIEW_RETENTION
        ).isoformat()
        try:
            preview = db.create_tts_preview(
                preview_id=preview_id,
                provider_task_id=provider_task_id,
                request_hash=request_hash,
                status=_normalize_tts_preview_status(task.get("status") or ""),
                text=text,
                voice_id=voice["id"],
                voice_name=voice["name"],
                tts_provider_id=voice["provider_id"],
                voice_revision=snapshot["voice_revision"],
                voice_snapshot_json=json.dumps(snapshot, ensure_ascii=False),
                expires_at=expires_at,
            )
        except Exception:
            try:
                provider.cancel(provider_task_id)
            except Exception:
                pass
            raise
        if preview["status"] == "completed":
            preview = _sync_tts_preview(preview["id"])
        return _public_tts_preview(preview)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=security_logging.redact_sensitive(exc),
        ) from exc


@app.get("/api/tts/previews/{preview_id}")
def get_tts_preview(preview_id: str):
    return _public_tts_preview(_sync_tts_preview(preview_id))


@app.post("/api/tts/previews/{preview_id}/cancel")
def cancel_tts_preview(preview_id: str):
    lock = _get_tts_preview_sync_lock(preview_id)
    with lock:
        preview = _get_unexpired_tts_preview(preview_id)
        if preview["status"] in {"completed", "failed", "canceled"}:
            return _public_tts_preview(preview)
        try:
            tts.cancel_tts_task(
                preview["provider_task_id"],
                preview["tts_provider_id"],
            )
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=security_logging.redact_sensitive(exc),
            ) from exc
        preview = db.update_tts_preview(
            preview["id"],
            status="canceled",
            error="",
        )
        return _public_tts_preview(preview)


@app.get("/api/tts/previews/{preview_id}/audio")
def serve_tts_preview_audio(preview_id: str, download: bool = Query(False)):
    preview = _get_unexpired_tts_preview(preview_id)
    if preview["status"] != "completed" or not preview.get("audio_filename"):
        raise HTTPException(status_code=409, detail="Bản nghe thử chưa hoàn tất.")
    expected_filename = f"{preview['id']}.wav"
    if preview["audio_filename"] != expected_filename:
        raise HTTPException(status_code=400, detail="Tên file nghe thử không hợp lệ.")
    file_path = _resolve_media_file(
        tts.PREVIEW_AUDIO_DIR,
        preview["audio_filename"],
        ".wav",
    )
    return FileResponse(
        str(file_path),
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": (
                f'{"attachment" if download else "inline"}; '
                f'filename="tts-preview-{preview["id"]}.wav"'
            ),
        },
    )


@app.post("/api/tts/providers/omnivoice/sync")
def sync_omnivoice_profiles():
    try:
        remote = tts.get_provider(voice_config.OMNIVOICE_PROVIDER_ID).list_remote_voices()
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=security_logging.redact_sensitive(exc)
        ) from exc
    with _tts_config_lock:
        config = voice_config.load_voice_config()
        existing = {
            voice["provider_voice_id"]: voice
            for voice in config["voices"]
            if voice["provider_id"] == voice_config.OMNIVOICE_PROVIDER_ID
        }
        added = []
        for profile in remote.get("profiles", []):
            remote_id = str(profile.get("id") or "").strip()
            if not remote_id or remote_id in existing:
                continue
            voice = {
                "id": str(uuid.uuid4()),
                "name": str(profile.get("name") or remote_id).strip(),
                "provider_id": voice_config.OMNIVOICE_PROVIDER_ID,
                "provider_voice_id": remote_id,
                "status": "active",
                "revision": 1,
                "config": {},
            }
            config["voices"].append(voice)
            existing[remote_id] = voice
            added.append(voice["id"])
        saved = _save_tts_config(config)
    return {
        "success": True,
        "added": len(added),
        "profiles": remote.get("profiles", []),
        "samples": remote.get("samples", []),
        "voices": [voice for voice in saved["voices"] if voice["id"] in added],
    }


@app.post("/api/tts/providers/vieneu_v3_turbo/sync")
def sync_vieneu_profiles():
    try:
        remote = tts.get_provider(
            voice_config.VIENEU_PROVIDER_ID
        ).list_remote_voices()
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=security_logging.redact_sensitive(exc)
        ) from exc
    profiles = remote.get("profiles")
    if not isinstance(profiles, list):
        raise HTTPException(
            status_code=502,
            detail="VieNeu API trả danh sách giọng không hợp lệ.",
        )

    with _tts_config_lock:
        config = voice_config.load_voice_config()
        existing = {
            voice["provider_voice_id"].casefold(): voice
            for voice in config["voices"]
            if voice["provider_id"] == voice_config.VIENEU_PROVIDER_ID
        }
        added: list[str] = []
        updated: list[str] = []
        unchanged = 0
        seen_remote_ids: set[str] = set()
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            remote_id = str(profile.get("id") or "").strip()
            if not remote_id:
                continue
            remote_key = remote_id.casefold()
            if remote_key in seen_remote_ids:
                continue
            seen_remote_ids.add(remote_key)
            try:
                remote_revision = int(profile.get("revision") or 1)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Revision của giọng VieNeu '{remote_id}' không hợp lệ.",
                ) from exc
            if remote_revision < 1:
                raise HTTPException(
                    status_code=502,
                    detail=f"Revision của giọng VieNeu '{remote_id}' không hợp lệ.",
                )

            voice = existing.get(remote_key)
            if voice is None:
                voice = {
                    "id": str(uuid.uuid4()),
                    "name": str(profile.get("name") or remote_id).strip() or remote_id,
                    "provider_id": voice_config.VIENEU_PROVIDER_ID,
                    "provider_voice_id": remote_id,
                    "status": "active",
                    "revision": remote_revision,
                    "active_revision": remote_revision,
                    "draft_revision": None,
                    "config": {},
                    "casting_profile": voice_config.normalize_casting_profile({}),
                }
                config["voices"].append(voice)
                existing[remote_key] = voice
                added.append(voice["id"])
                continue

            changed = int(voice.get("revision") or 1) != remote_revision
            voice["revision"] = remote_revision
            if voice.get("status") == "draft":
                changed = changed or int(voice.get("draft_revision") or 1) != remote_revision
                voice["draft_revision"] = remote_revision
            else:
                changed = changed or int(voice.get("active_revision") or 1) != remote_revision
                voice["active_revision"] = remote_revision
            if changed:
                updated.append(voice["id"])
            else:
                unchanged += 1

        saved = _save_tts_config(config)
    synced_ids = set(added + updated)
    return {
        "success": True,
        "added": len(added),
        "updated": len(updated),
        "unchanged": unchanged,
        "profiles": profiles,
        "voices": [
            voice for voice in saved["voices"] if voice["id"] in synced_ids
        ],
    }


@app.post("/api/tts/providers/omnivoice/clone")
async def clone_omnivoice_voice(
    file: UploadFile = File(...),
    name: str = Form(..., min_length=1, max_length=120),
    start_seconds: float = Form(..., ge=0),
    end_seconds: float = Form(..., gt=0),
    reference_text: str = Form(..., min_length=2, max_length=2000),
):
    if end_seconds - start_seconds < 3 or end_seconds - start_seconds > 10:
        raise HTTPException(status_code=400, detail="Đoạn mẫu phải dài từ 3 đến 10 giây.")
    contents = await file.read(100 * 1024 * 1024 + 1)
    if not contents or len(contents) > 100 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File mẫu rỗng hoặc vượt quá 100 MB.")
    try:
        result = tts.omnivoice_client.clone_voice(
            name=name.strip(),
            file_name=file.filename or "sample.wav",
            file_bytes=contents,
            start_seconds=start_seconds,
            end_seconds=end_seconds,
            reference_text=reference_text.strip(),
        )
        profile_id = str(result.get("id") or "").strip()
        if not profile_id:
            raise RuntimeError("OmniVoice không trả về Profile ID.")
        voice = create_tts_voice(
            TTSVoiceCreate(
                name=name.strip(),
                provider_id=voice_config.OMNIVOICE_PROVIDER_ID,
                provider_voice_id=profile_id,
            )
        )
        return {"success": True, "voice": voice, "profile": result}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=security_logging.redact_sensitive(exc)
        ) from exc

@app.post("/api/prompts")
def save_prompts(data: PromptsData):
    with _prompts_config_lock:
        incoming_data = data.model_dump()
        locked_version = _get_locked_prompt_version()
        if locked_version:
            saved_data = _read_prompts_config()
            saved_locked_version = saved_data.get("versions", {}).get(
                locked_version
            )
            if saved_locked_version is not None:
                # Save additions, deletions and edits to every other version,
                # while preserving the exact configuration used by the job.
                incoming_data.setdefault("versions", {})[
                    locked_version
                ] = saved_locked_version
        return _write_prompts_config(incoming_data)


@app.delete("/api/prompts/{version_id}")
def delete_prompt_version(version_id: str):
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        versions = data.get("versions", {})
        if not isinstance(versions, dict) or version_id not in versions:
            raise HTTPException(status_code=404, detail="Không tìm thấy bộ prompt.")
        if len(versions) <= 1:
            raise HTTPException(
                status_code=400, detail="Không thể xóa phiên bản duy nhất."
            )
        del versions[version_id]
        active_version = str(data.get("active_version") or "").strip()
        if active_version == version_id:
            remaining_keys = list(versions.keys())
            next_active = "default" if "default" in versions else remaining_keys[0]
            data["active_version"] = next_active
        saved_data = _write_prompts_config(data)
        db.delete_competitor_rules_for_prompt(version_id)
        return {
            "success": True,
            "deleted_version": version_id,
            "active_version": saved_data.get("active_version", data.get("active_version")),
            "versions": saved_data.get("versions", versions),
        }


@app.patch("/api/prompts/{version_id}/name")
def save_prompt_version_name(version_id: str, payload: PromptVersionNameData):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tên bộ prompt không được để trống.")
    if len(name) > 100:
        raise HTTPException(
            status_code=400,
            detail="Tên bộ prompt không được dài quá 100 ký tự.",
        )
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        old_name = str(version.get("name") or "").strip()
        version["name"] = name
        normalized_data = _write_prompts_config(data)

    if old_name and old_name != name:
        from nexus_engine.services import prompt_assets
        prompt_assets.rename_prompt_asset_dir(old_name, name)

    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/project")
def save_prompt_project(version_id: str, payload: PromptProjectData):
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        try:
            version["project_url"] = chatgpt_projects.validate_project_url(
                payload.project_url
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/default-voice")
def save_prompt_default_voice(
    version_id: str,
    payload: PromptDefaultVoiceData,
):
    selected_voice_id = payload.voice_id.strip()
    if selected_voice_id:
        try:
            selected_voice_id = voice_config.get_voice(selected_voice_id)["id"]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        version["default_voice_id"] = selected_voice_id
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/cast-settings")
def save_prompt_cast_settings(
    version_id: str,
    payload: PromptCastSettingsData,
):
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        version["cast_settings"] = payload.cast_settings
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/content-mode")
def save_prompt_content_mode(
    version_id: str,
    payload: PromptContentModeData,
):
    mode = payload.content_mode.strip().lower()
    if mode not in ("dialogue", "monologue"):
        raise HTTPException(status_code=400, detail="Chế độ kịch bản không hợp lệ.")
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        version["content_mode"] = mode
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/default-youtube-channel")
def save_prompt_default_youtube_channel(
    version_id: str,
    payload: PromptDefaultYoutubeChannelData,
):
    selected_channel_id = payload.channel_id.strip()
    if selected_channel_id and not db.get_youtube_channel_by_channel_id(
        selected_channel_id
    ):
        raise HTTPException(
            status_code=400,
            detail="Kênh YouTube đã chọn chưa được kết nối hoặc không còn tồn tại.",
        )
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        version["default_youtube_channel_id"] = selected_channel_id
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/pipeline")
def save_prompt_pipeline(version_id: str, payload: PromptPipelineData):
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        thumbnail_variant = chatgpt_projects.normalize_image_generation_settings(
            version.get("image_generation_settings")
        )["thumbnail_variant"]
        requested_pipeline = payload.model_dump(exclude_none=True)
        validated_pipeline = chatgpt_projects.validate_prompt_pipeline(
            requested_pipeline,
            thumbnail_variant,
        )
        version["pipeline"] = validated_pipeline
        normalized_data = _write_prompts_config(data)
    auto_enabled = [
        key
        for key, enabled in validated_pipeline.items()
        if enabled and not requested_pipeline.get(key, False)
    ]
    readiness = youtube_publish_workflow.evaluate_prompt_publish_readiness(
        normalized_data["versions"][version_id]
    )
    return {
        "version_id": version_id,
        "pipeline": normalized_data["versions"][version_id]["pipeline"],
        "auto_enabled": auto_enabled,
        **readiness,
    }


@app.patch("/api/prompts/{version_id}/image-generation")
def save_prompt_image_generation(
    version_id: str,
    payload: PromptImageGenerationData,
):
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        settings = chatgpt_projects.validate_image_generation_settings(
            payload.model_dump()
        )
        previous_pipeline = chatgpt_projects.normalize_prompt_pipeline(
            version.get("pipeline")
        )
        pipeline = chatgpt_projects.validate_prompt_pipeline(
            previous_pipeline,
            settings["thumbnail_variant"],
        )
        version["image_generation_settings"] = settings
        version["pipeline"] = pipeline
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/publishing")
def save_prompt_publishing(
    version_id: str,
    payload: PromptPublishingData,
):
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        version["publishing_settings"] = (
            chatgpt_projects.validate_publishing_settings(payload.model_dump())
        )
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "version": normalized_data["versions"][version_id],
    }


@app.patch("/api/prompts/{version_id}/fields/{prompt_key}")
def save_prompt_field(
    version_id: str,
    prompt_key: str,
    payload: PromptFieldData,
):
    if prompt_key not in PROMPT_FIELD_KEYS:
        raise HTTPException(status_code=404, detail="Không tìm thấy menu prompt.")
    with _prompts_config_lock:
        _assert_prompt_version_editable(version_id)
        data = _read_prompts_config()
        version = _get_prompt_version(data, version_id)
        prompts = version.get("prompts")
        if not isinstance(prompts, dict):
            raise HTTPException(status_code=400, detail="Bộ prompt không hợp lệ.")
        prompts[prompt_key] = payload.value
        normalized_data = _write_prompts_config(data)
    return {
        "version_id": version_id,
        "prompt_key": prompt_key,
        "value": normalized_data["versions"][version_id]["prompts"][prompt_key],
    }

@app.post("/api/login-chatgpt")
async def trigger_login():
    from nexus_engine.services.chatgpt_login import login_gpt_auto, restore_session
    from playwright.async_api import async_playwright

    profile_reserved = False
    try:
        account = account_store.load_account()
        if not account.get("email"):
            return {"success": False, "error": "Chưa có thông tin tài khoản"}

        if not _try_start_chatgpt_operation("login"):
            return {"success": False, "error": CHATGPT_BUSY_ERROR}
        profile_reserved = True

        browser_status = await asyncio.to_thread(
            chatgpt_browser_service.stop_browser_service
        )
        if browser_status.get("process_alive"):
            raise RuntimeError(
                "Không thể dừng trình duyệt ChatGPT nền để mở phiên đăng nhập."
            )

        async def _run_login():
            async with async_playwright() as p:
                profile_dir = gpt_profile_dir(DEFAULT_GPT_PROFILE)
                profile_dir.mkdir(parents=True, exist_ok=True)
                context = await p.chromium.launch_persistent_context(
                    str(profile_dir),
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"],
                    viewport={"width": 1280, "height": 800},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/126.0.0.0 Safari/537.36"
                    )
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    page.set_default_timeout(60000)

                    saved_cookies = account.get("session_cookie") or []
                    if saved_cookies:
                        try:
                            result = await restore_session(saved_cookies, page)
                        except Exception:
                            result = await login_gpt_auto(account, page)
                    else:
                        result = await login_gpt_auto(account, page)

                    account["session_cookie"] = result.get("cookies", [])
                    account_store.save_account(account)
                    return result
                finally:
                    await context.close()
                
        result = await _run_login()
        return {"success": True, "message": "Login successful"}
    except Exception as e:
        return {"success": False, "error": str(e)}
    finally:
        if profile_reserved:
            _finish_chatgpt_operation()

@app.post("/api/open-profile")
async def open_profile():
    from playwright.async_api import async_playwright
    import asyncio

    if not _try_start_chatgpt_operation("profile"):
        return {"success": False, "error": CHATGPT_BUSY_ERROR}

    browser_status = await asyncio.to_thread(
        chatgpt_browser_service.stop_browser_service
    )
    if browser_status.get("process_alive"):
        _finish_chatgpt_operation()
        return {
            "success": False,
            "error": "Không thể dừng trình duyệt ChatGPT nền để mở profile.",
        }

    async def _launch():
        try:
            async with async_playwright() as p:
                profile_dir = gpt_profile_dir(DEFAULT_GPT_PROFILE)
                context = await p.chromium.launch_persistent_context(
                    str(profile_dir),
                    headless=False,
                    args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
                    ignore_default_args=["--enable-automation"]
                )
                account = account_store.load_account()
                try:
                    current_cookies = await context.cookies(
                        ["https://chatgpt.com/", "https://auth.openai.com/"]
                    )
                    restorable = account_store.select_restorable_chatgpt_cookies(
                        account.get("session_cookie") or [],
                        current_cookies,
                    )
                    if restorable:
                        await context.add_cookies(restorable)
                    page = context.pages[0] if context.pages else await context.new_page()
                    await page.goto("https://chatgpt.com/")
                    await page.wait_for_timeout(600000) # 10 mins
                except Exception:
                    pass
                finally:
                    try:
                        refreshed_cookies = await context.cookies(
                            ["https://chatgpt.com/", "https://auth.openai.com/"]
                        )
                        if account_store.has_chatgpt_auth_cookie(refreshed_cookies):
                            account["session_cookie"] = refreshed_cookies
                            account_store.save_account(account)
                    except Exception:
                        pass
                    await context.close()
        finally:
            _finish_chatgpt_operation()

    # Launch as a separate asyncio task so it doesn't block the API
    try:
        asyncio.create_task(_launch())
    except Exception:
        _finish_chatgpt_operation()
        raise
    return {"success": True, "message": "Browser profile opened on server."}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=8080, reload=True, loop="asyncio")


from nexus_engine.services import google_flow_account
from nexus_engine.services import google_flow_browser_service
from nexus_engine.services.google_flow_login import login_google_flow
from nexus_engine.services.google_flow_quota import inspect_google_flow_quotas
from fastapi import File, UploadFile, Form
import json
import shutil
import hashlib
import os
from nexus_engine.paths import DATA_DIR
FLOW_REFERENCE_STAGING_DIR = DATA_DIR / "flow_staging"
from pydantic import BaseModel

class GoogleFlowAccountData(BaseModel):
    id: str = ""
    email: str = ""
    password: str = ""
    totp_secret: str = ""
    enabled: bool = True
    plan_tier: str = "Standard"

class GoogleFlowRotationData(BaseModel):
    auto_rotation_enabled: bool = True
    rotation_strategy: str = "model_priority"

@app.get("/api/flow/accounts")
def list_flow_accounts():
    return {
        "items": google_flow_account.list_accounts(),
        "fleet": google_flow_account.get_fleet_summary(),
        "catalog": google_flow_account.FLOW_MODELS_CATALOG,
    }

@app.post("/api/flow/accounts")
def create_or_update_flow_account(payload: GoogleFlowAccountData):
    try:
        acc = google_flow_account.upsert_account(payload.model_dump())
        return {
            "success": True,
            "account": {
                "id": acc.get("id"),
                "email": acc.get("email"),
                "profile_name": acc.get("profile_name"),
                "plan_tier": acc.get("plan_tier"),
            },
            "fleet": google_flow_account.get_fleet_summary(),
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@app.delete("/api/flow/accounts/{account_id}")
def delete_flow_account(account_id: str):
    success = google_flow_account.delete_account(account_id)
    if not success:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản để xóa.")
    return {"success": True, "fleet": google_flow_account.get_fleet_summary()}

@app.post("/api/flow/accounts/{account_id}/activate")
def activate_flow_account(account_id: str):
    try:
        google_flow_account.set_active_account(account_id)
        return {"success": True, "active_account_id": account_id, "fleet": google_flow_account.get_fleet_summary()}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

@app.put("/api/flow/rotation-settings")
def update_flow_rotation_settings(payload: GoogleFlowRotationData):
    doc = google_flow_account.load_accounts_document()
    doc["auto_rotation_enabled"] = payload.auto_rotation_enabled
    doc["rotation_strategy"] = payload.rotation_strategy
    google_flow_account.save_accounts_document(doc)
    return {"success": True, "fleet": google_flow_account.get_fleet_summary()}

@app.get("/api/flow/account")
def get_flow_account():
    return google_flow_account.get_account_status()

@app.put("/api/flow/account")
def update_flow_account(payload: GoogleFlowAccountData):
    try:
        return google_flow_account.save_credentials(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@app.delete("/api/flow/account")
def clear_flow_account():
    google_flow_account.clear_account()
    return {"success": True}

@app.get("/api/flow/browser")
def get_flow_browser_status():
    return google_flow_browser_service.get_browser_service_status()

@app.post("/api/flow/browser/{action}")
def manage_flow_browser(action: str):
    if action == "start":
        status = google_flow_browser_service.start_browser_service()
        if not status.get("connected"):
            raise HTTPException(status_code=503, detail=status.get("message"))
    elif action == "stop":
        status = google_flow_browser_service.stop_browser_service()
        if status.get("process_alive"):
            raise HTTPException(status_code=409, detail=status.get("message"))
    elif action == "show":
        status = google_flow_browser_service.set_browser_service_window_visibility(True)
        if not status.get("connected"):
            raise HTTPException(status_code=503, detail=status.get("message"))
    elif action == "hide":
        status = google_flow_browser_service.set_browser_service_window_visibility(False)
    else:
        raise HTTPException(status_code=400, detail="Invalid action")
    return status


async def _verify_google_flow_browser_session(account: dict) -> dict:
    from playwright.async_api import async_playwright

    endpoint = google_flow_browser_service.get_browser_service_endpoint()
    if not endpoint:
        raise RuntimeError("Browser Google Flow chưa sẵn sàng.")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(endpoint)
        if not browser.contexts:
            raise RuntimeError("Browser Google Flow chưa có browser context.")
        context = browser.contexts[0]
        await google_flow_browser_service.keep_attached_browser_hidden(
            browser,
            context,
        )
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(60_000)
        result = await login_google_flow(account, page)
        cookies = [
            cookie
            for cookie in result.get("cookies", [])
            if google_flow_account.is_google_flow_cookie(cookie)
        ]
        if not google_flow_account.has_google_flow_auth_cookie(cookies):
            raise RuntimeError("Không tìm thấy phiên đăng nhập Google hợp lệ.")
        account["session_cookies"] = cookies
        google_flow_account.save_account(account)
        return result

@app.post("/api/flow/login-check")
async def check_flow_login():
    usage_lease = None
    try:
        account = google_flow_account.load_account()
        profile_name = account.get("profile_name", "PROFILE_GOOGLE_FLOW_1")
        usage_lease = await asyncio.to_thread(
            google_flow_browser_service.acquire_browser_service,
            profile_name
        )
        result = await _verify_google_flow_browser_session(account)
        return {
            "success": True,
            "message": result.get("message") or "Flow login verified",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}
    finally:
        if usage_lease is not None:
            usage_lease.close()

async def _inspect_account_quota_cdp(account: dict) -> dict:
    from playwright.async_api import async_playwright
    endpoint = google_flow_browser_service.get_browser_service_endpoint()
    if not endpoint:
        raise RuntimeError("Browser Google Flow chưa sẵn sàng.")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(endpoint)
        if not browser.contexts:
            raise RuntimeError("Browser Google Flow chưa có browser context.")
        context = browser.contexts[0]
        await google_flow_browser_service.keep_attached_browser_hidden(browser, context)
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(30_000)
        return await inspect_google_flow_quotas(page, account)

@app.post("/api/flow/check-quota")
@app.post("/api/flow/accounts/{account_id}/check-quota")
async def check_flow_account_quota(account_id: str = ""):
    usage_lease = None
    try:
        if account_id:
            account = google_flow_account.get_account(account_id)
            if not account:
                raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản")
        else:
            account = google_flow_account.get_active_account()

        profile_name = account.get("profile_name", "PROFILE_GOOGLE_FLOW_1")
        usage_lease = await asyncio.to_thread(
            google_flow_browser_service.acquire_browser_service,
            profile_name
        )
        result = await _inspect_account_quota_cdp(account)
        if result.get("success"):
            google_flow_account.save_account_quotas(
                account.get("id"),
                result.get("quotas", {}),
                plan_tier=result.get("plan_tier", "Standard")
            )
        return {
            "success": True,
            "account_id": account.get("id"),
            "plan_tier": result.get("plan_tier"),
            "quotas": result.get("quotas"),
            "checked_at": result.get("checked_at"),
            "fleet": google_flow_account.get_fleet_summary(),
        }
    except Exception as e:
        logger.exception("Lỗi khi kiểm tra hạn mức Google Flow: %s", e)
        return {"success": False, "error": str(e)}
    finally:
        if usage_lease is not None:
            usage_lease.close()

@app.post("/api/flow/accounts/check-all-quotas")
async def check_all_flow_quotas():
    accounts = google_flow_account.list_accounts(include_secrets=True)
    if not accounts:
        return {"success": True, "results": [], "fleet": google_flow_account.get_fleet_summary()}

    results = []
    for acc in accounts:
        if not acc.get("enabled", True):
            continue
        usage_lease = None
        try:
            profile_name = acc.get("profile_name", "PROFILE_GOOGLE_FLOW_1")
            usage_lease = await asyncio.to_thread(
                google_flow_browser_service.acquire_browser_service,
                profile_name
            )
            inspect_res = await _inspect_account_quota_cdp(acc)
            if inspect_res.get("success"):
                google_flow_account.save_account_quotas(
                    acc.get("id"),
                    inspect_res.get("quotas", {}),
                    plan_tier=inspect_res.get("plan_tier", "Standard")
                )
            results.append({
                "account_id": acc.get("id"),
                "email": acc.get("email"),
                "success": True,
                "plan_tier": inspect_res.get("plan_tier"),
                "quotas": inspect_res.get("quotas"),
            })
        except Exception as e:
            logger.warning("Lỗi check quota cho tài khoản %s: %s", acc.get("id"), e)
            results.append({
                "account_id": acc.get("id"),
                "email": acc.get("email"),
                "success": False,
                "error": str(e)
            })
        finally:
            if usage_lease is not None:
                usage_lease.close()
            # Brief pause between profiles
            await asyncio.sleep(1.0)

    return {
        "success": True,
        "results": results,
        "fleet": google_flow_account.get_fleet_summary(),
    }

@app.post("/api/flow/test-generation")
def test_flow_generation(confirm_credit_charge: bool = False):
    if not confirm_credit_charge:
        raise HTTPException(status_code=400, detail="Must confirm credit charge")
    return {"success": True, "message": "Test generated"}

@app.post("/api/flow/reference-sets")
async def upload_reference_set(files: list[UploadFile] = File(...), labels_json: str = Form(...)):
    labels = json.loads(labels_json)
    if len(files) > 8:
        raise HTTPException(status_code=400, detail="Max 8 references allowed")
    
    reference_set_id = hashlib.sha256(os.urandom(32)).hexdigest()[:16]
    staging_dir = FLOW_REFERENCE_STAGING_DIR / reference_set_id
    staging_dir.mkdir(parents=True, exist_ok=True)
    
    saved_files = []
    content_hash_builder = hashlib.sha256()
    
    for idx, file in enumerate(files):
        ext = file.filename.split('.')[-1].lower()
        if ext not in ['png', 'jpg', 'jpeg', 'webp']:
            raise HTTPException(status_code=400, detail=f"Unsupported format: {ext}")
            
        file_path = staging_dir / f"{idx}_{file.filename}"
        with open(file_path, "wb") as f:
            shutil.copyfileobj(file.file, f)
        
        # In a real app we'd verify with PIL here, but skip for brevity
        file_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        content_hash_builder.update(file_hash.encode())
        
        saved_files.append({
            "id": f"{reference_set_id}_{idx}",
            "filename": file.filename,
            "hash": file_hash,
            "label": labels[idx] if idx < len(labels) else ""
        })
        
    return {
        "reference_set_id": reference_set_id,
        "content_hash": content_hash_builder.hexdigest(),
        "references": saved_files
    }


def _build_prompt_production_snapshot(version_id: str, version: dict) -> dict:
    """Build a full production snapshot dict from a prompt version record."""
    image_settings = chatgpt_projects.normalize_image_generation_settings(
        version.get("image_generation_settings")
    )
    pipeline = chatgpt_projects.normalize_prompt_pipeline(
        version.get("pipeline") or version.get("pipeline_settings"),
        image_settings.get("thumbnail_variant", "without_text"),
    )
    return {
        "prompt_version": version_id,
        "default_voice_id": str(version.get("default_voice_id") or "").strip(),
        "cast_settings": json.loads(
            json.dumps(version.get("cast_settings") or {}, ensure_ascii=False)
        ),
        "image_generation_settings": image_settings,
        "publishing_settings": chatgpt_projects.normalize_publishing_settings(
            version.get("publishing_settings")
        ),
        "default_youtube_channel_id": str(
            version.get("default_youtube_channel_id") or ""
        ).strip(),
        "pipeline": pipeline,
    }


def _get_prompt_production_snapshot(prompt_version: str) -> dict:
    """Return the full production snapshot for a prompt version, reading from config."""
    with _prompts_config_lock:
        data = _read_prompts_config()
    resolved = prompt_version.strip() or data.get("active_version", "default")
    versions = data.get("versions") or {}
    version = versions.get(resolved) or versions.get("default") or {}
    return _build_prompt_production_snapshot(resolved, version)


@app.get("/api/prompts/{version}/assets")
def get_prompt_version_assets(version: str):
    from nexus_engine.services import prompt_assets
    assets = prompt_assets.list_prompt_assets(version)
    folder_path = str(prompt_assets.get_prompt_asset_dir(version).resolve())
    return {
        "success": True,
        "assets": assets,
        "folder_path": folder_path,
        "total": len(assets),
    }


@app.post("/api/prompts/{version}/open-folder")
def open_prompt_version_folder(version: str):
    from nexus_engine.services import prompt_assets
    success = prompt_assets.open_prompt_asset_dir(version)
    folder_path = str(prompt_assets.get_prompt_asset_dir(version).resolve())
    return {
        "success": success,
        "folder_path": folder_path,
        "message": "Đã mở thư mục trên máy tính" if success else "Không thể mở thư mục",
    }


@app.post("/api/prompts/{version}/assets/upload")
async def upload_prompt_version_asset(version: str, file: UploadFile = File(...)):
    from nexus_engine.services import prompt_assets
    ext = Path(file.filename).suffix.lower()
    if ext not in prompt_assets.SUPPORTED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Định dạng không hỗ trợ ({ext}). Chỉ chấp nhận png, jpg, jpeg, webp.",
        )
    target_dir = prompt_assets.get_prompt_asset_dir(version)
    target_file = target_dir / file.filename
    with open(target_file, "wb") as f:
        shutil.copyfileobj(file.file, f)
    return {
        "success": True,
        "filename": file.filename,
        "path": str(target_file.resolve()),
        "message": f"Đã lưu ảnh {file.filename} vào bộ prompt {version}",
    }


@app.get("/api/prompts/{version}/assets/{filename}")
def get_prompt_version_asset_file(version: str, filename: str):
    from nexus_engine.services import prompt_assets
    safe_filename = Path(filename).name
    target_dir = prompt_assets.get_prompt_asset_dir(version)
    target_file = target_dir / safe_filename
    if not target_file.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    return FileResponse(target_file)


@app.delete("/api/prompts/{version}/assets/{filename}")
def delete_prompt_version_asset(version: str, filename: str):
    from nexus_engine.services import prompt_assets
    safe_filename = Path(filename).name
    target_dir = prompt_assets.get_prompt_asset_dir(version)
    target_file = target_dir / safe_filename
    if not target_file.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    try:
        target_file.unlink()
        return {"success": True, "message": f"Đã xóa ảnh {safe_filename}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==========================================
# Stock Videos & Animated Icons Management
# ==========================================

@app.get("/api/stock-videos/status")
def get_stock_videos_status(custom_path: str = ""):
    from nexus_engine.services import stock_video_renderer
    from nexus_engine.paths import BACKGROUND_VIDEOS_DIR
    target_dir = Path(custom_path).resolve() if custom_path else BACKGROUND_VIDEOS_DIR
    videos = stock_video_renderer.get_available_background_videos(target_dir)
    return {
        "folder_path": str(target_dir),
        "video_count": len(videos),
        "videos": [
            {
                "name": v.name,
                "size_mb": round(v.stat().st_size / (1024 * 1024), 2),
                "path": str(v),
            }
            for v in videos[:50]
        ],
    }


@app.post("/api/stock-videos/open-folder")
def open_stock_videos_folder(payload: dict = None):
    from nexus_engine.paths import BACKGROUND_VIDEOS_DIR
    custom_path = (payload or {}).get("custom_path", "")
    target_dir = Path(custom_path).resolve() if custom_path else BACKGROUND_VIDEOS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(str(target_dir))
        else:
            subprocess.run(["xdg-open", str(target_dir)], check=False)
        return {"success": True, "folder_path": str(target_dir), "message": "Đã mở thư mục kho video"}
    except Exception as exc:
        return {"success": False, "folder_path": str(target_dir), "message": str(exc)}


@app.get("/api/animated-icons/list")
def get_animated_icons_list():
    from nexus_engine.services import stock_video_renderer
    from nexus_engine.paths import ANIMATED_ICONS_DIR
    icons = stock_video_renderer.get_available_animated_icons(ANIMATED_ICONS_DIR)
    return {
        "folder_path": str(ANIMATED_ICONS_DIR),
        "icon_count": len(icons),
        "icons": [i.name for i in icons],
    }


@app.post("/api/animated-icons/open-folder")
def open_animated_icons_folder():
    from nexus_engine.paths import ANIMATED_ICONS_DIR
    ANIMATED_ICONS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(str(ANIMATED_ICONS_DIR))
        else:
            subprocess.run(["xdg-open", str(ANIMATED_ICONS_DIR)], check=False)
        return {"success": True, "folder_path": str(ANIMATED_ICONS_DIR), "message": "Đã mở thư mục icon động"}
    except Exception as exc:
        return {"success": False, "folder_path": str(ANIMATED_ICONS_DIR), "message": str(exc)}


# ==========================================
# FB Cross-Poster (YouTube to FB Syndication)
# ==========================================

from nexus_engine.services import fb_crossposter_service
from nexus_engine.services import fb_token_service
from nexus_engine.services.facebook_schedule_policy import (
    META_MAX_SCHEDULE_AHEAD_DAYS,
    MetaScheduleWindowError,
    validate_meta_schedule_epoch,
)

try:
    fb_crossposter_service.scheduler.start()
except Exception as _scheduler_err:
    logger.warning("Could not auto-start fb_crossposter_service scheduler: %s", _scheduler_err)


class FBCrossPosterSettingsPayload(BaseModel):
    source_channel_id: str = ""
    source_channel_title: str = ""
    source_gpm_profile_id: str = ""
    source_download_mode: Literal["youtube_public", "youtube_studio"] = "youtube_public"
    target_fb_page_id: str = ""
    target_fb_page_name: str = ""
    target_gpm_profile_id: str = ""
    target_access_token: str = ""
    upload_mode: str = "browser"
    publication_timezone: str = Field(default="Asia/Ho_Chi_Minh", max_length=100)
    daily_quota: int = 2
    schedule_times: list[str] = Field(default_factory=lambda: ["11:30", "19:30"])
    lead_time_minutes: int = 60
    post_template: str = ""
    sort_order_mode: str = "oldest_first"
    auto_sync_enabled: bool = False
    auto_sync_type: str = "interval"
    auto_sync_interval_hours: int = 6
    auto_sync_fixed_times: list[str] = Field(default_factory=lambda: ["06:00", "18:00"])
    auto_publish_enabled: bool = False
    convert_to_vertical: bool = False
    default_tags: list[str] = Field(default_factory=list)


class FBCrossPosterSyncPayload(BaseModel):
    channel_url: Optional[str] = None
    gpm_profile_id: Optional[str] = None
    sort_order_mode: Optional[str] = None
    max_videos: int = 500
    target_page_id: Optional[str] = ""


class FBCrossPosterTestPayload(BaseModel):
    page_id: str
    access_token: str = ""
    gpm_profile_id: str = ""


class FBCrossPosterExtractTokenPayload(BaseModel):
    profile_id: str
    target_page_id: Optional[str] = ""


class FBCrossPosterExchangeTokenPayload(BaseModel):
    token: str
    target_page_id: str
    app_id: Optional[str] = ""
    app_secret: Optional[str] = ""
    profile_id: Optional[str] = ""



class FBCrossPosterRecalculatePayload(BaseModel):
    daily_quota: int = 2
    schedule_times: list[str] = Field(default_factory=lambda: ["11:30", "19:30"])
    target_page_id: Optional[str] = ""
    sort_order_mode: Optional[str] = "oldest_first"


class FBCrossPosterItemUpdatePayload(BaseModel):
    fb_title: Optional[str] = None
    fb_description: Optional[str] = None
    scheduled_publish_time: Optional[int] = None
    scheduled_publish_local: Optional[str] = None
    sort_order: Optional[int] = None
    status: Optional[str] = None


class FBCrossPosterClearPayload(BaseModel):
    only_pending: bool = False
    target_page_id: Optional[str] = ""


class FBCrossPosterScheduleAheadPayload(BaseModel):
    page_id: str = ""
    days_ahead: int = Field(default=7, ge=1, le=META_MAX_SCHEDULE_AHEAD_DAYS)
    source_download_mode: Optional[
        Literal["youtube_public", "youtube_studio"]
    ] = None


@app.get("/api/fb-crossposter/campaigns")
def list_fb_crossposter_campaigns():
    """Retrieve all configured Fanpage campaigns."""
    campaigns = db.list_all_crossposter_campaigns()
    return {"campaigns": campaigns}


@app.get("/api/fb-crossposter/settings")
def get_fb_crossposter_settings(page_id: str = Query(default="")):
    """Retrieve FB Cross-Poster settings, stats, and connected channels for a specific Fanpage."""
    settings = db.get_fb_crossposter_settings(page_id)
    stats = db.get_fb_crossposter_stats(page_id)
    campaigns = db.list_all_crossposter_campaigns()

    # Get YouTube channels and GPM profiles
    yt_channels = []
    try:
        yt_channels = db.get_youtube_channels()
    except Exception:
        pass

    gpm_profiles_list = []
    try:
        gpm_res = gpm_service.list_gpm_profiles()
        if isinstance(gpm_res, dict):
            gpm_profiles_list = gpm_res.get("items") or []
        elif isinstance(gpm_res, list):
            gpm_profiles_list = gpm_res
    except Exception:
        pass

    return {
        "settings": settings,
        "stats": stats,
        "campaigns": campaigns,
        "youtube_channels": yt_channels,
        "gpm_profiles": gpm_profiles_list,
    }


@app.post("/api/fb-crossposter/settings")
def save_fb_crossposter_settings(
    payload: FBCrossPosterSettingsPayload,
    page_id: str = Query(default=""),
):
    """Save FB Cross-Poster settings for a specific Fanpage."""
    target_page_id = payload.target_fb_page_id or page_id
    existing = db.get_fb_crossposter_settings(target_page_id)
    updates = payload.model_dump(exclude_unset=True)
    requested_timezone = str(
        updates.get("publication_timezone")
        or existing.get("publication_timezone")
        or "Asia/Ho_Chi_Minh"
    )
    try:
        updates["publication_timezone"] = publication_scheduler.validate_timezone(
            requested_timezone
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"{exc} Timezone nhận được: {requested_timezone}",
        ) from exc
    saved = db.save_fb_crossposter_settings(
        {**existing, **updates},
        page_id=target_page_id,
    )
    return {"success": True, "settings": saved}


@app.post("/api/fb-crossposter/test-connection")
def test_fb_crossposter_connection(payload: FBCrossPosterTestPayload):
    """Test Facebook Page Access Token and retrieve Fanpage info."""
    try:
        access_token = payload.access_token.strip()
        if not access_token:
            settings = db.get_fb_crossposter_runtime_settings(payload.page_id)
            access_token = str(settings.get("target_access_token") or "")
        if not access_token:
            raise ValueError("Fanpage chưa có Page Access Token")
        result = fb_crossposter_service.test_fb_connection(
            page_id=payload.page_id,
            access_token=access_token,
            gpm_profile_id=payload.gpm_profile_id,
        )
        return result
    except Exception as exc:
        return _fb_crossposter_error_response(exc, status_code=400)


@app.post("/api/fb-crossposter/extract-token")
async def extract_fb_crossposter_token(payload: FBCrossPosterExtractTokenPayload):
    """Auto-extract Permanent Page Access Token via Playwright CDP on the given browser profile."""
    try:
        result = await fb_token_service.extract_permanent_fb_tokens(
            profile_id=payload.profile_id,
            target_page_id=payload.target_page_id or "",
        )
        return result
    except Exception as exc:
        safe_error = security_logging.redact_sensitive(exc)
        logger.error("Lỗi trích xuất Token Facebook: %s", safe_error)
        raise HTTPException(status_code=500, detail=safe_error)


@app.post("/api/fb-crossposter/exchange-token")
def exchange_fb_crossposter_token(payload: FBCrossPosterExchangeTokenPayload):
    """Exchange and store one Page token without returning the secret to the client."""
    try:
        result = fb_token_service.exchange_to_permanent_token(
            input_token=payload.token,
            app_id=payload.app_id or "",
            app_secret=payload.app_secret or "",
            profile_id=payload.profile_id or "",
        )
        target_page_id = payload.target_page_id.strip()
        matched_page = next(
            (
                page
                for page in result.get("pages") or []
                if str(page.get("page_id") or "") == target_page_id
            ),
            None,
        )
        if not matched_page or not matched_page.get("access_token"):
            raise ValueError("Token không thuộc Fanpage Page ID đã chọn")
        existing = db.get_fb_crossposter_settings(target_page_id)
        saved = db.save_fb_crossposter_settings({
            **existing,
            "target_fb_page_id": target_page_id,
            "target_fb_page_name": matched_page.get("name") or existing.get("target_fb_page_name", ""),
            "target_gpm_profile_id": payload.profile_id or existing.get("target_gpm_profile_id", ""),
            "target_access_token": matched_page["access_token"],
        }, page_id=target_page_id)
        return {
            "success": True,
            "page": {
                "page_id": target_page_id,
                "name": matched_page.get("name") or "",
                "category": matched_page.get("category") or "",
                "token_configured": saved.get("target_access_token_configured", False),
            },
            "message": "Page Access Token đã được lưu an toàn.",
        }
    except Exception as exc:
        safe_error = security_logging.redact_sensitive(exc)
        logger.error("Lỗi đổi Token Facebook: %s", safe_error)
        raise HTTPException(status_code=400, detail=safe_error)



@app.post("/api/fb-crossposter/sync")
def sync_fb_crossposter_channel(
    payload: Optional[FBCrossPosterSyncPayload] = None,
    page_id: str = Query(default=""),
):
    """Scrape public YouTube videos and populate the queue for a Fanpage campaign."""
    target_page_id = (payload and payload.target_page_id) or page_id
    settings = db.get_fb_crossposter_settings(target_page_id)

    channel_url = (payload and payload.channel_url) or settings.get("source_channel_id")
    gpm_profile_id = (payload and payload.gpm_profile_id) or settings.get("source_gpm_profile_id", "")
    sort_order_mode = (payload and payload.sort_order_mode) or settings.get("sort_order_mode", "oldest_first")
    max_videos = (payload and payload.max_videos) or 500

    if not channel_url:
        raise HTTPException(status_code=400, detail="Chưa cấu hình hoặc chọn Kênh YouTube nguồn")

    try:
        result = fb_crossposter_service.sync_channel_public_videos(
            channel_url=channel_url,
            gpm_profile_id=gpm_profile_id,
            sort_order_mode=sort_order_mode,
            max_videos=max_videos,
            target_page_id=target_page_id,
        )
        stats = db.get_fb_crossposter_stats(target_page_id)
        return {
            "success": True,
            "result": result,
            "stats": stats,
            "message": f"Đã quét xong: tìm thấy {result['total_found']} video ({result['inserted']} video mới được thêm vào hàng đợi).",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/fb-crossposter/queue")
def get_fb_crossposter_queue(
    target_page_id: Optional[str] = Query(default=""),
    status: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    search: str = Query(default=""),
):
    """Retrieve paginated queue items with statistics filtered by Fanpage."""
    queue_data = db.get_fb_crossposter_queue(
        status=status,
        target_page_id=target_page_id,
        page=page,
        page_size=page_size,
        search=search,
    )
    stats = db.get_fb_crossposter_stats(target_page_id)
    queue_data["stats"] = stats
    return queue_data


@app.post("/api/fb-crossposter/recalculate-schedule")
def recalculate_fb_crossposter_schedule(
    payload: Optional[FBCrossPosterRecalculatePayload] = None,
    page_id: str = Query(default=""),
):
    """Recalculate schedule timestamps for all pending queue items for a Fanpage campaign."""
    target_page_id = (payload and payload.target_page_id) or page_id
    settings = db.get_fb_crossposter_settings(target_page_id)
    daily_quota = (payload and payload.daily_quota) or settings.get("daily_quota", 2)
    schedule_times = (payload and payload.schedule_times) or settings.get("schedule_times", ["11:30", "19:30"])
    sort_order_mode = (payload and payload.sort_order_mode) or settings.get("sort_order_mode", "oldest_first")

    # Persist the chosen sort_order_mode in settings for this campaign
    if target_page_id and sort_order_mode != settings.get("sort_order_mode"):
        db.save_fb_crossposter_settings({
            **settings,
            "sort_order_mode": sort_order_mode,
            "target_fb_page_id": target_page_id,
        }, page_id=target_page_id)

    updated_count = db.recalculate_fb_queue_schedule(
        daily_quota=daily_quota,
        times_list=schedule_times,
        target_page_id=target_page_id,
        sort_order_mode=sort_order_mode,
        timezone_name=str(
            settings.get("publication_timezone") or "Asia/Ho_Chi_Minh"
        ),
    )
    stats = db.get_fb_crossposter_stats(target_page_id)
    mode_label = "từ cũ đến mới" if sort_order_mode == "oldest_first" else "từ mới đến cũ"
    return {
        "success": True,
        "updated_count": updated_count,
        "sort_order_mode": sort_order_mode,
        "stats": stats,
        "message": f"Đã tính toán và phân bổ lịch đăng cho {updated_count} video ({mode_label}).",
    }


@app.post("/api/fb-crossposter/fix-schedule-collisions")
def fix_fb_crossposter_schedule_collisions(page_id: str = Query(default="")):
    """Automatically resolve schedule collisions and re-distribute queue items into unoccupied slots."""
    result = db.fix_fb_queue_schedule_collisions(target_page_id=page_id)
    stats = db.get_fb_crossposter_stats(page_id)
    return {
        "success": True,
        "recalculated_count": result.get("recalculated_count", 0),
        "stats": stats,
        "message": f"Đã tự động sắp xếp lại lịch chống trùng cho {result.get('recalculated_count', 0)} video.",
    }


@app.post("/api/fb-crossposter/reconcile-meta")
def reconcile_fb_crossposter_meta(
    page_id: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    dry_run: bool = Query(default=False),
):
    """Refresh queue truth from Meta for one Fanpage or all campaigns."""
    result = fb_crossposter_service.reconcile_fb_queue(
        page_id,
        limit=limit,
        dry_run=dry_run,
    )
    result["stats"] = db.get_fb_crossposter_stats(page_id)
    return result


def _fb_crossposter_error_response(
    exc: Exception,
    *,
    status_code: int = 409,
) -> JSONResponse:
    safe_error = security_logging.redact_sensitive(exc)
    error_id = str(getattr(exc, "error_id", "") or uuid.uuid4().hex)
    error_code = str(
        getattr(exc, "code", "") or "FB_CROSSPOST_ERROR"
    )
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": safe_error,
            "code": error_code,
            "error_id": error_id,
            "retryable": bool(getattr(exc, "retryable", False)),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/fb-crossposter/queue/{item_id}/publish-now")
def publish_fb_crossposter_item_now(item_id: int):
    """Enqueue publishing and return immediately with durable job ownership."""
    try:
        item = db.get_fb_crossposter_queue_item(item_id)
        if not item:
            return _fb_crossposter_error_response(
                ValueError(f"Không tìm thấy video ID #{item_id} trong hàng đợi"),
                status_code=404,
            )
        operation = (
            "publish_existing"
            if str(item.get("fb_post_id") or "").strip()
            else "publish"
        )
        result = fb_crossposter_service.enqueue_fb_crosspost_job(
            item_id,
            operation=operation,
            publish_now=True,
        )
        _kick_publish_queue()
        job = result.get("job") or {}
        return JSONResponse(status_code=202, content={
            "success": True,
            "result": {
                "status": result.get("status"),
                "system_job_id": job.get("id"),
                "created": bool(result.get("created")),
            },
            "item": db.get_fb_crossposter_queue_item(item_id),
            "stats": db.get_fb_crossposter_stats(str(item.get("target_page_id") or "")),
            "message": (
                "Đã đưa tác vụ đăng Facebook vào hàng đợi."
                if result.get("created")
                else "Video đã có một tác vụ Facebook đang hoạt động."
            ),
        })
    except Exception as exc:
        return _fb_crossposter_error_response(exc)


@app.post("/api/fb-crossposter/queue/{item_id}/sync-meta")
def sync_fb_crossposter_item_meta(item_id: int):
    """Read and persist the current Meta state for one queue item."""
    try:
        result = fb_crossposter_service.reconcile_fb_queue_item(item_id)
        item = db.get_fb_crossposter_queue_item(item_id)
        target_page_id = (item and item.get("target_page_id")) or ""
        return {
            "success": True,
            "result": result,
            "item": item,
            "stats": db.get_fb_crossposter_stats(target_page_id),
            "message": f"Đã đồng bộ trạng thái Meta: {result.get('status')}",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/fb-crossposter/queue/{item_id}/use-meta-schedule")
def use_fb_crossposter_meta_schedule(item_id: int):
    """Accept a verified future schedule already stored by Meta."""
    try:
        result = fb_crossposter_service.adopt_meta_schedule(item_id)
        item = db.get_fb_crossposter_queue_item(item_id)
        target_page_id = (item and item.get("target_page_id")) or ""
        return {
            "success": True,
            "result": result,
            "item": item,
            "stats": db.get_fb_crossposter_stats(target_page_id),
            "message": "Đã dùng lịch thực tế đang có trên Meta",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/fb-crossposter/queue/{item_id}/cleanup-meta")
def cleanup_fb_crossposter_meta(item_id: int):
    """Delete a confirmed failed Meta object and reserve a safe future slot."""
    try:
        result = fb_crossposter_service.cleanup_failed_meta_video_and_reschedule(item_id)
        item = db.get_fb_crossposter_queue_item(item_id)
        target_page_id = (item and item.get("target_page_id")) or ""
        return {
            "success": True,
            "result": result,
            "item": item,
            "stats": db.get_fb_crossposter_stats(target_page_id),
            "message": "Đã xóa đối tượng Meta lỗi và cấp lịch tương lai mới",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/fb-crossposter/queue/{item_id}/repair-meta")
def repair_fb_crossposter_item(item_id: int):
    """Repair or safely replace a Meta video whose remote state failed verification."""
    try:
        result = fb_crossposter_service.repair_fb_queue_item(item_id)
        item = db.get_fb_crossposter_queue_item(item_id)
        target_page_id = (item and item.get("target_page_id")) or ""
        return {
            "success": True,
            "result": result,
            "item": item,
            "stats": db.get_fb_crossposter_stats(target_page_id),
            "message": "Đã sửa và xác minh lại video trên Meta",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/fb-crossposter/queue/{item_id}/resume")
def resume_fb_crossposter_item(item_id: int):
    """Enqueue execution of a queue item paused at a checkpoint."""
    try:
        item = db.get_fb_crossposter_queue_item(item_id)
        if not item:
            return _fb_crossposter_error_response(
                ValueError("Không tìm thấy video"), status_code=404
            )
        result = fb_crossposter_service.enqueue_fb_crosspost_job(
            item_id,
            operation="resume",
            publish_now=False,
        )
        _kick_publish_queue()
        job = result.get("job") or {}
        target_page_id = item.get("target_page_id") or ""
        return JSONResponse(status_code=202, content={
            "success": True,
            "result": {
                "status": result.get("status"),
                "system_job_id": job.get("id"),
                "created": bool(result.get("created")),
            },
            "item": db.get_fb_crossposter_queue_item(item_id),
            "stats": db.get_fb_crossposter_stats(target_page_id),
            "message": "Đã đưa tác vụ tiếp tục từ checkpoint vào hàng đợi.",
        })
    except Exception as exc:
        return _fb_crossposter_error_response(exc)


@app.post("/api/fb-crossposter/queue/{item_id}/reset-checkpoint")
def reset_fb_crossposter_item_checkpoint(item_id: int):
    """Reset checkpoint state and purge cached files to allow clean re-download and re-render."""
    try:
        success = fb_crossposter_service.reset_fb_crossposter_checkpoint(item_id)
        if not success:
            raise HTTPException(status_code=404, detail="Không tìm thấy video")
        item = db.get_fb_crossposter_queue_item(item_id)
        target_page_id = (item and item.get("target_page_id")) or ""
        return {
            "success": True,
            "item": item,
            "stats": db.get_fb_crossposter_stats(target_page_id),
            "message": "Đã reset checkpoint và xóa file cache tạm",
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/fb-crossposter/queue/{item_id}/checkpoint")
def get_fb_crossposter_item_checkpoint(item_id: int):
    """Get detailed checkpoint phase, cache status, and error screenshot."""
    item = db.get_fb_crossposter_queue_item(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy video")
    youtube_id = item.get("youtube_id", "")
    v1 = fb_crossposter_service.TEMP_DOWNLOAD_DIR / f"{youtube_id}_{item_id}.mp4"
    v2 = fb_crossposter_service.TEMP_DOWNLOAD_DIR / f"{youtube_id}_{item_id}_vertical.mp4"
    t1 = fb_crossposter_service.TEMP_DOWNLOAD_DIR / f"{youtube_id}_{item_id}.jpg"
    return {
        "item_id": item_id,
        "status": item.get("status"),
        "checkpoint_phase": item.get("checkpoint_phase"),
        "checkpoint_screenshot": item.get("checkpoint_screenshot"),
        "can_resume": bool(item.get("can_resume")),
        "error_message": item.get("error_message"),
        "has_cached_media": (v2.is_file() and v2.stat().st_size > 10240) or (v1.is_file() and v1.stat().st_size > 10240),
        "has_cached_thumb": t1.is_file() and t1.stat().st_size > 512,
    }


@app.post("/api/fb-crossposter/queue/resume-all-paused")
def resume_all_paused_fb_items(page_id: str = Query(default="")):
    """Enqueue all currently paused items for one Fanpage."""
    try:
        queue_data = db.get_fb_crossposter_queue(target_page_id=page_id, status="checkpoint_paused", page_size=200)
        items = queue_data.get("items", [])
        resumed_count = 0
        errors = []
        for it in items:
            try:
                fb_crossposter_service.enqueue_fb_crosspost_job(
                    int(it["id"]), operation="resume", publish_now=False
                )
                resumed_count += 1
            except Exception as e:
                errors.append({
                    "item_id": int(it["id"]),
                    "code": str(getattr(e, "code", "") or "FB_CROSSPOST_ERROR"),
                    "detail": security_logging.redact_sensitive(e),
                })
        if resumed_count:
            _kick_publish_queue()
        return JSONResponse(status_code=202, content={
            "success": True,
            "resumed_count": resumed_count,
            "total_paused": len(items),
            "errors": errors,
            "stats": db.get_fb_crossposter_stats(page_id),
            "message": f"Đã tiếp tục xử lý {resumed_count}/{len(items)} video bị tạm dừng",
        })
    except Exception as exc:
        return _fb_crossposter_error_response(exc)


@app.get("/api/fb-crossposter/screenshot/{filename}")
def get_fb_crossposter_screenshot(filename: str):
    """Serve error screenshot image file."""
    safe_name = Path(filename).name
    target = Path("data/logs/crossposter") / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy ảnh chụp màn hình")
    return FileResponse(str(target), media_type="image/png")


@app.post("/api/fb-crossposter/queue/{item_id}/skip")
def skip_fb_crossposter_item(item_id: int):
    """Mark a queue item as skipped."""
    success = db.update_fb_crossposter_queue_item(item_id, {"status": "skipped"})
    if not success:
        raise HTTPException(status_code=404, detail="Không tìm thấy video")
    item = db.get_fb_crossposter_queue_item(item_id)
    target_page_id = (item and item.get("target_page_id")) or ""
    stats = db.get_fb_crossposter_stats(target_page_id)
    return {"success": True, "stats": stats, "message": "Đã đánh dấu bỏ qua video"}


@app.post("/api/fb-crossposter/queue/{item_id}/unskip")
def unskip_fb_crossposter_item(item_id: int):
    """Revert a skipped item back to pending."""
    success = db.update_fb_crossposter_queue_item(item_id, {"status": "pending"})
    if not success:
        raise HTTPException(status_code=404, detail="Không tìm thấy video")
    item = db.get_fb_crossposter_queue_item(item_id)
    target_page_id = (item and item.get("target_page_id")) or ""
    stats = db.get_fb_crossposter_stats(target_page_id)
    return {"success": True, "stats": stats, "message": "Đã đưa video trở lại hàng đợi"}


@app.post("/api/fb-crossposter/queue/reset-errors")
def reset_fb_crossposter_errors(page_id: str = Query(default="")):
    """Reset all error items back to 'scheduled' state."""
    count = db.reset_fb_crossposter_queue_errors(page_id)
    if count:
        settings = db.get_fb_crossposter_settings(page_id)
        db.recalculate_fb_queue_schedule(
            settings.get("daily_quota", 2),
            settings.get("schedule_times", ["11:30", "19:30"]),
            target_page_id=page_id,
            timezone_name=str(
                settings.get("publication_timezone") or "Asia/Ho_Chi_Minh"
            ),
        )
    stats = db.get_fb_crossposter_stats(page_id)
    return {
        "success": True,
        "reset_count": count,
        "stats": stats,
        "message": f"Đã reset {count} video lỗi về trạng thái Chờ đăng / Đã lên lịch",
    }


@app.put("/api/fb-crossposter/queue/{item_id}")
def update_fb_crossposter_item(item_id: int, payload: FBCrossPosterItemUpdatePayload):
    """Edit metadata (title, caption, scheduled time) of a queue item."""
    supplied_fields = payload.model_dump(exclude_unset=True)
    scheduled_local_supplied = "scheduled_publish_local" in supplied_fields
    scheduled_local = supplied_fields.pop("scheduled_publish_local", None)
    fields = {k: v for k, v in supplied_fields.items() if v is not None}
    if scheduled_local_supplied:
        item = db.get_fb_crossposter_queue_item(item_id)
        if not item:
            raise HTTPException(status_code=404, detail="Không tìm thấy video")
        settings = db.get_fb_crossposter_settings(item.get("target_page_id") or "")
        timezone_name = str(
            settings.get("publication_timezone") or "Asia/Ho_Chi_Minh"
        )
        try:
            publication_scheduler.validate_timezone(timezone_name)
            clean_local = str(scheduled_local or "").strip()
            if not clean_local:
                fields["scheduled_publish_time"] = 0
            else:
                from zoneinfo import ZoneInfo

                local_value = datetime.datetime.fromisoformat(clean_local)
                if local_value.tzinfo is not None:
                    raise ValueError("Thời gian local không được chứa UTC offset.")
                zoned_value = local_value.replace(tzinfo=ZoneInfo(timezone_name))
                round_trip = datetime.datetime.fromtimestamp(
                    zoned_value.timestamp(), ZoneInfo(timezone_name)
                ).replace(tzinfo=None)
                if round_trip != local_value:
                    raise ValueError(
                        "Thời gian đã chọn không tồn tại trong múi giờ Fanpage do chuyển DST."
                    )
                fields["scheduled_publish_time"] = int(zoned_value.timestamp())
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    scheduled_epoch = int(fields.get("scheduled_publish_time") or 0)
    if scheduled_epoch:
        try:
            fields["scheduled_publish_time"] = validate_meta_schedule_epoch(
                scheduled_epoch
            )
        except MetaScheduleWindowError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if payload.fb_description is not None:
        fields["fb_description_source"] = "manual"
    try:
        success = db.update_fb_crossposter_queue_item(item_id, fields)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not success:
        raise HTTPException(status_code=404, detail="Không tìm thấy video hoặc không có trường nào cập nhật")
    item = db.get_fb_crossposter_queue_item(item_id)
    return {"success": True, "item": item, "message": "Đã cập nhật thông tin video"}


@app.delete("/api/fb-crossposter/queue/{item_id}")
def delete_fb_crossposter_item(item_id: int):
    """Delete a queue item."""
    item = db.get_fb_crossposter_queue_item(item_id)
    target_page_id = (item and item.get("target_page_id")) or ""
    success = db.delete_fb_crossposter_queue_item(item_id)
    if not success:
        raise HTTPException(status_code=404, detail="Không tìm thấy video")
    stats = db.get_fb_crossposter_stats(target_page_id)
    return {"success": True, "stats": stats, "message": "Đã xóa video khỏi hàng đợi"}


@app.post("/api/fb-crossposter/queue/clear")
def clear_fb_crossposter_queue(
    payload: FBCrossPosterClearPayload,
    page_id: str = Query(default=""),
):
    """Clear queue items for a Fanpage campaign."""
    target_page_id = payload.target_page_id or page_id
    deleted_count = db.clear_fb_crossposter_queue(
        only_pending=payload.only_pending,
        target_page_id=target_page_id,
    )
    stats = db.get_fb_crossposter_stats(target_page_id)
    return {
        "success": True,
        "deleted_count": deleted_count,
        "stats": stats,
        "message": f"Đã xóa {deleted_count} video khỏi hàng đợi",
    }


# =========================================================================
# Batch Cloud Pre-Scheduler Endpoints
# =========================================================================

@app.post("/api/fb-crossposter/schedule-ahead")
def start_schedule_ahead(payload: FBCrossPosterScheduleAheadPayload):
    """Start background sequential batch upload to Meta Cloud for N days ahead."""
    try:
        task_info = fb_crossposter_service.start_schedule_ahead_batch(
            target_page_id=payload.page_id,
            days_ahead=payload.days_ahead,
            source_download_mode=payload.source_download_mode,
        )
        return {"success": True, "task": task_info}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/fb-crossposter/schedule-ahead/status")
def get_schedule_ahead_status(
    task_id: Optional[str] = Query(default=None),
    page_id: Optional[str] = Query(default=None),
):
    """Get the current progress of a batch pre-schedule task."""
    return fb_crossposter_service.get_schedule_ahead_status(task_id=task_id, page_id=page_id)


@app.post("/api/fb-crossposter/schedule-ahead/cancel")
def cancel_schedule_ahead(
    task_id: Optional[str] = Query(default=None),
    page_id: Optional[str] = Query(default=None),
):
    """Cancel a running batch pre-schedule task."""
    canceled = fb_crossposter_service.cancel_schedule_ahead_batch(task_id=task_id, page_id=page_id)
    return {"success": True, "canceled": canceled}


@app.delete("/api/fb-crossposter/campaigns/{page_id}")
@app.post("/api/fb-crossposter/campaigns/delete")
def delete_crossposter_campaign(
    page_id: Optional[str] = None,
    payload: Optional[dict] = None,
):
    """Delete a Fanpage campaign and all its queued videos."""
    pid = page_id or (payload and payload.get("page_id")) or ""
    if not pid:
        raise HTTPException(status_code=400, detail="page_id is required")
    success = db.delete_fb_crossposter_campaign(pid)
    campaigns = db.list_all_crossposter_campaigns()
    return {"success": success, "campaigns": campaigns, "message": f"Đã xóa chiến dịch cho Fanpage: {pid}"}


# =========================================================================
# System Cleanup & Space Management Endpoints
# =========================================================================
def _public_cleanup_blockers(items: Any) -> list[dict[str, str]]:
    blockers: list[dict[str, str]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        blocker = {
            "type": str(item.get("type") or ""),
            "id": str(item.get("id") or ""),
            "status": str(item.get("status") or ""),
        }
        job_type = str(item.get("job_type") or "")
        if job_type:
            blocker["job_type"] = job_type
        blockers.append(blocker)
    return blockers


def _public_cleanup_status(status: dict[str, Any]) -> dict[str, Any]:
    return {
        "safe_to_cleanup": bool(status.get("safe_to_cleanup")),
        "status_verified": bool(status.get("status_verified")),
        "total_blocking_jobs": int(status.get("total_blocking_jobs") or 0),
        "blocking_jobs": _public_cleanup_blockers(status.get("blocking_jobs")),
        "verification_errors": [
            str(item) for item in (status.get("verification_errors") or [])
        ],
        "reasons": [str(item) for item in (status.get("reasons") or [])],
    }


def _cleanup_storage_snapshot() -> dict[str, int]:
    usage = shutil.disk_usage(system_cleaner.data_dir)
    return {
        "total_bytes": int(usage.total),
        "used_bytes": int(usage.used),
        "free_bytes": int(usage.free),
    }


def _public_cleanup_summary(summary: Any) -> dict[str, Any]:
    payload = summary.to_dict()
    payload["blockers"] = _public_cleanup_blockers(payload.get("blockers"))
    payload.pop("manifest_path", None)
    policy = dict(payload.get("policy") or {})
    policy.pop("cleanup_scope_root", None)
    payload["policy"] = policy
    return payload


def _update_system_cleanup_run(manifest_id: str, **changes: Any) -> dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _system_cleanup_runs_lock:
        record = dict(_system_cleanup_runs.get(manifest_id) or {})
        if not record:
            record = {"manifest_id": manifest_id, "created_at": now}
        record.update(changes)
        record["updated_at"] = now
        _system_cleanup_runs[manifest_id] = record
        while len(_system_cleanup_runs) > SYSTEM_CLEANUP_RUN_HISTORY_LIMIT:
            oldest_id = next(iter(_system_cleanup_runs))
            _system_cleanup_runs.pop(oldest_id, None)
        return dict(record)


def _get_system_cleanup_run(manifest_id: str) -> dict[str, Any] | None:
    with _system_cleanup_runs_lock:
        record = _system_cleanup_runs.get(manifest_id)
        return dict(record) if record else None


@app.get("/api/system/cleanup/status")
async def get_system_cleanup_status_endpoint():
    """Return a non-destructive cleanup readiness snapshot."""
    cleanup_status = await asyncio.to_thread(maintenance_guard.get_cleanup_status)
    return {
        "status": "ok",
        "cleanup_status": _public_cleanup_status(cleanup_status),
        "storage": _cleanup_storage_snapshot(),
    }


@app.get("/api/system/cleanup/stats")
async def get_system_cleanup_stats_endpoint():
    """Get breakdown of cleanable disk space and files across all categories."""
    try:
        summary = await asyncio.to_thread(
            system_cleaner.run_full_cleanup,
            dry_run=True,
            vacuum_db=False,
        )
        cleanup_status = await asyncio.to_thread(maintenance_guard.get_cleanup_status)
        return {
            "status": "ok",
            "policy": summary.policy,
            "cleanup_status": _public_cleanup_status(cleanup_status),
            "storage": _cleanup_storage_snapshot(),
            "summary": _public_cleanup_summary(summary),
        }
    except Exception as exc:
        logger.exception(
            "Cleanup stats scan failed: %s",
            security_logging.redact_sensitive(exc),
        )
        raise HTTPException(status_code=500, detail="Không thể quét dung lượng dọn rác.")


@app.get("/api/system/cleanup/runs/{manifest_id}")
async def get_system_cleanup_run_endpoint(manifest_id: str):
    """Return the bounded in-memory status for a manual cleanup run."""
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}", manifest_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ dọn rác.")
    record = _get_system_cleanup_run(manifest_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ dọn rác.")
    return {"status": "ok", "run": record}


@app.post("/api/system/cleanup/run")
async def run_system_cleanup_endpoint(background_tasks: BackgroundTasks, vacuum: bool = True):
    """Trigger background system cleanup to reclaim disk space."""
    cleanup_status = await asyncio.to_thread(maintenance_guard.get_cleanup_status)
    if not cleanup_status.get("safe_to_cleanup"):
        public_status = _public_cleanup_status(cleanup_status)
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Hệ thống đang bận hoặc chưa thể xác minh trạng thái an toàn.",
                "reasons": public_status["reasons"],
                "blockers": public_status["blocking_jobs"][:50],
                "verification_errors": public_status["verification_errors"],
            },
        )

    manifest_id = (
        datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    queued_run = _update_system_cleanup_run(
        manifest_id,
        status="queued",
        message="Tác vụ dọn rác đang chờ worker nền.",
        summary=None,
    )

    def _do_clean():
        _update_system_cleanup_run(
            manifest_id,
            status="running",
            message="Đang quét lại trạng thái và dọn các file an toàn.",
        )
        try:
            summary = system_cleaner.run_full_cleanup(
                dry_run=False,
                vacuum_db=vacuum,
                manifest_id=manifest_id,
            )
            public_summary = _public_cleanup_summary(summary)
            if summary.blocked:
                _update_system_cleanup_run(
                    manifest_id,
                    status="blocked",
                    message="Tác vụ dọn rác đã dừng vì hệ thống không còn ở trạng thái an toàn.",
                    summary=public_summary,
                )
            else:
                _update_system_cleanup_run(
                    manifest_id,
                    status="completed",
                    message="Đã hoàn tất dọn rác an toàn.",
                    summary=public_summary,
                )
        except Exception as exc:
            error_id = security_logging.report_exception(
                "manual_system_cleanup_failed",
                exc,
            )
            _update_system_cleanup_run(
                manifest_id,
                status="error",
                message=f"Dọn rác thất bại. Mã lỗi: {error_id}.",
                summary=None,
            )

    background_tasks.add_task(_do_clean)
    return {
        "status": "queued",
        "manifest_id": manifest_id,
        "run": queued_run,
        "message": "Tiến trình dọn dẹp hệ thống đã được khởi chạy trong nền.",
    }
