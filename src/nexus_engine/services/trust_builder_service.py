"""Trust Builder Service: Orchestrator, session runner, and scoring engine.

Coordinates warmup sessions, calculates 100-point trust heuristic scores,
generates contextual AI comments, and records granular activity logs.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import random
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nexus_engine.services import (
    chatgpt_runtime,
    chatgpt_worker,
    database as db,
    human_behavior as hb,
    security_logging,
    trust_builder_comments,
    trust_builder_safety as safety,
)
from nexus_engine.services.channel_scanner_service import (
    channel_browser_session,
    cleanup_owned_page,
    inspect_profile_browser_readiness,
    is_profile_browser_busy,
    parse_profile_target,
)
from nexus_engine.services.gpm_service import get_gpm_profile_detail, resolve_market_language_config
from nexus_engine.services.gpm_youtube_automation import verify_youtube_login
from nexus_engine.services.proxy_utils import parse_proxy_url
from nexus_engine.services.trust_builder_actions import (
    ACTION_PERFORMED,
    action_audit_feature_eligibility,
    action_audit_channel_branding,
    action_browse_and_pick_video,
    action_browse_and_read_comments,
    action_refocus_video_player,
    action_comment_video,
    action_collect_video_context,
    action_get_current_youtube_video_id,
    action_like_video,
    action_search_and_pick_video,
    action_subscribe_channel,
    action_watch_video,
)
from nexus_engine.services.youtube_comments import extract_youtube_video_id

logger = logging.getLogger(__name__)

TRUST_JOB_TYPE = "trust_builder_session"
ENGAGEMENT_ACTIONS = ("like", "comment", "subscribe")

def is_engagement_action_favorable(
    action_type: str,
    persona: str,
    timezone_name: str,
    now_utc: datetime.datetime | None = None,
) -> bool:
    """Check if the current local time of the channel is favorable for an engagement action."""
    if persona == "legacy_uniform":
        return True

    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("Asia/Ho_Chi_Minh")

    current_dt = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(tz)
    time_val = current_dt.hour + (current_dt.minute / 60.0)

    if persona == "night_owl":
        return time_val >= 17.0 or time_val < 2.0

    if action_type == "like":
        return True

    is_lunch = 11.5 <= time_val <= 13.5
    is_evening = 18.0 <= time_val <= 23.0
    return is_lunch or is_evening


# Mutex lock per plan_id to prevent concurrent runs on the same plan
_plan_locks: dict[int, asyncio.Lock] = {}
_plan_guard = asyncio.Lock()


async def _get_plan_lock(plan_id: int) -> asyncio.Lock:
    async with _plan_guard:
        if plan_id not in _plan_locks:
            _plan_locks[plan_id] = asyncio.Lock()
        return _plan_locks[plan_id]


def calculate_trust_score(plan: dict[str, Any], stats: dict[str, Any]) -> int:
    """Calculate an internal readiness score; this is not a YouTube trust score."""
    score = 0.0

    # 1. Warm-up duration (Max 15 pts) - explicitly based on plan age.
    created_at_str = str(plan.get("created_at") or "")
    days_active = 1
    if created_at_str:
        try:
            created_dt = datetime.datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
            days_active = max(1, (datetime.datetime.now(datetime.timezone.utc) - created_dt).days)
        except Exception:
            days_active = 1
    score += min(days_active / 14.0, 1.0) * 15.0

    # 2. Verified branding completeness (Max 15 pts)
    checklist = plan.get("branding_checklist") or {}
    branding_fields = ("avatar", "banner", "about", "handle", "contact_email", "country")
    checked_count = sum(checklist.get(field) is True for field in branding_fields)
    score += min(checked_count / len(branding_fields), 1.0) * 15.0

    # 3. Feature Eligibility (Max 10 pts)
    flevel = str(checklist.get("feature_level", "standard")).lower()
    if flevel == "advanced":
        score += 10.0
    elif flevel == "intermediate":
        score += 6.0

    # 4. Total Videos Watched (Max 15 pts)
    watched_count = int(stats.get("watch_count") or plan.get("total_videos_watched") or 0)
    score += min(watched_count / 30.0, 1.0) * 15.0

    # 5. Total Searches (Max 10 pts)
    search_count = int(stats.get("search_count") or plan.get("total_searches") or 0)
    score += min(search_count / 20.0, 1.0) * 10.0

    # 6. Watch Duration & Retention (Max 10 pts)
    total_seconds = float(stats.get("total_watch_seconds") or 0.0)
    avg_seconds = total_seconds / max(1, watched_count)
    # Benchmark: Average watch >= 90 seconds per video yields max score
    score += min(avg_seconds / 90.0, 1.0) * 10.0

    # 7. Social Engagement (Likes, Comments, Subs) (Max 15 pts)
    likes = int(stats.get("like_count") or plan.get("total_likes") or 0)
    comments = int(stats.get("comment_count") or plan.get("total_comments") or 0)
    subs = int(stats.get("subscribe_count") or plan.get("total_subscriptions") or 0)
    eng_score = ((min(likes / 15.0, 1.0) * 0.4) + (min(comments / 5.0, 1.0) * 0.3) + (min(subs / 5.0, 1.0) * 0.3)) * 15.0
    score += eng_score

    # 8. Activity Consistency (Active Days) (Max 10 pts)
    active_days = int(stats.get("active_days") or 0)
    score += min(active_days / 7.0, 1.0) * 10.0

    final_score = int(round(min(100.0, max(0.0, score))))
    return final_score


def engagement_requirements_met(plan: dict[str, Any], stats: dict[str, Any]) -> bool:
    """Require at least one verified action for every enabled high-risk engagement."""
    if int(plan.get("daily_comment_target") or 0) > 0 and int(stats.get("comment_count") or 0) <= 0:
        return False
    if int(plan.get("daily_subscribe_target") or 0) > 0 and int(stats.get("subscribe_count") or 0) <= 0:
        return False
    return True


def _normalize_action_result(result: Any) -> dict[str, str]:
    if isinstance(result, dict):
        return {
            "status": str(result.get("status") or "failed"),
            "reason_code": str(result.get("reason_code") or ""),
            "message": str(result.get("message") or ""),
        }
    return {"status": str(result or "failed"), "reason_code": "", "message": ""}


def _activity_local_date(value: str, timezone: ZoneInfo) -> datetime.date | None:
    try:
        parsed = datetime.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(timezone).date()


def _daily_engagement_attempts(plan_id: int, timezone_name: str) -> dict[str, int]:
    try:
        timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        timezone = ZoneInfo("Asia/Ho_Chi_Minh")
    local_today = datetime.datetime.now(datetime.timezone.utc).astimezone(timezone).date()
    counts = {action: 0 for action in ENGAGEMENT_ACTIONS}
    for log in db.list_trust_activity_logs(plan_id, limit=200):
        if _activity_local_date(str(log.get("executed_at") or ""), timezone) != local_today:
            continue
        activity_type = str(log.get("activity_type") or "").lower()
        for action in ENGAGEMENT_ACTIONS:
            if activity_type in {action, f"{action}_attempt"}:
                counts[action] += 1
                break
    return counts


def get_daily_work_state(
    plan: dict[str, Any],
    daily_stats: dict[str, Any],
) -> dict[str, Any]:
    """Return pending daily work with bounded engagement retries."""
    phase = str(plan.get("warmup_phase") or "phase_1_consumer")
    needs_search = int(daily_stats.get("search_count") or 0) < int(plan.get("daily_search_target") or 0)
    needs_watch = int(daily_stats.get("watch_count") or 0) < int(plan.get("daily_watch_target") or 0)
    attempts = {action: 0 for action in ENGAGEMENT_ACTIONS}
    if phase == "phase_2_engage":
        attempts = _daily_engagement_attempts(
            int(plan.get("id") or 0),
            str(plan.get("publication_timezone") or "Asia/Ho_Chi_Minh"),
        )
    pending: dict[str, bool] = {action: False for action in ENGAGEMENT_ACTIONS}
    exhausted: dict[str, bool] = {action: False for action in ENGAGEMENT_ACTIONS}
    if phase == "phase_2_engage":
        stat_keys = {
            "like": "like_count",
            "comment": "comment_count",
            "subscribe": "subscribe_count",
        }
        target_keys = {
            "like": "daily_like_target",
            "comment": "daily_comment_target",
            "subscribe": "daily_subscribe_target",
        }
        for action in ENGAGEMENT_ACTIONS:
            target = int(plan.get(target_keys[action]) or 0)
            completed = int(daily_stats.get(stat_keys[action]) or 0)
            max_attempts = max(target * 3, target + 2) if target > 0 else 0
            exhausted[action] = target > 0 and attempts[action] >= max_attempts and completed < target
            pending[action] = target > 0 and completed < target and not exhausted[action]

    base_complete = not needs_search and not needs_watch
    engagement_pending = any(pending.values())
    engagement_complete = not engagement_pending
    return {
        "needs_search": needs_search,
        "needs_watch": needs_watch,
        "base_complete": base_complete,
        "engagement_pending": engagement_pending,
        "engagement_complete": engagement_complete,
        "pending": pending,
        "attempts": attempts,
        "exhausted": exhausted,
        "daily_complete": base_complete and engagement_complete,
    }


def _record_engagement_result(
    *,
    plan_id: int,
    action: str,
    result: Any,
    target_url: str,
    target_title: str,
    extra_detail: dict[str, Any] | None = None,
) -> dict[str, str]:
    normalized = _normalize_action_result(result)
    status = normalized["status"]
    performed = status == ACTION_PERFORMED
    detail = {
        "status": status,
        "reason_code": normalized["reason_code"],
        **(extra_detail or {}),
    }
    db.create_trust_activity_log(
        plan_id=plan_id,
        activity_type=action if performed else f"{action}_attempt",
        target_url=target_url,
        target_title=target_title,
        detail_json=detail,
        success=performed,
        error_message="" if performed else normalized["message"],
    )
    return normalized


LANGUAGE_COMMENT_TEMPLATES: dict[str, list[str]] = {
    "vi": [
        "Video phân tích rất chi tiết và dễ hiểu, cảm ơn kênh nhiều!",
        "Nội dung chia sẻ rất thực tế và giá trị. Hóng các video tiếp theo của kênh.",
        "Góc nhìn rất hay và sâu sắc, giải thích rất rõ ràng ạ.",
        "Thông tin rất hữu ích cho người mới tìm hiểu như mình. Like mạnh!",
        "Cảm ơn bạn đã tổng hợp đầy đủ và dễ nắm bắt.",
        "Kênh làm nội dung ngày càng chất lượng. Chúc kênh ngày càng phát triển!",
    ],
    "es": [
        "¡Excelente video! La explicación es súper clara y concisa.",
        "Muy buen análisis, me sirvió muchísimo la información. ¡Gracias por compartir!",
        "Gran contenido, directo al punto y con datos muy útiles. ¡Un like bien merecido!",
        "Me gustó mucho este enfoque, aprendí cosas nuevas. Esperando el próximo video.",
        "Explicado de una forma muy didáctica y agradable. ¡Felicidades por el trabajo!",
        "Muy buen resumen de este tema, me suscribo para no perderme lo siguiente.",
    ],
    "de": [
        "Sehr gut erklärt und auf den Punkt gebracht! Vielen Dank fürs Teilen.",
        "Tolles Video mit sehr wertvollen Einblicken. Hat mir wirklich sehr geholfen!",
        "Super strukturierte Übersicht, genau das habe ich gesucht. Daumen hoch!",
        "Sehr informative Zusammenfassung, freue mich schon auf das nächste Video.",
        "Klasse Analyse, verständlich und nachvollziehbar dargestellt. Weiter so!",
    ],
    "fr": [
        "Excellente vidéo, très claire et bien structurée ! Merci pour le partage.",
        "Analyse très pertinente, j'ai beaucoup appris grâce à cette explication.",
        "Contenu de grande qualité, simple à comprendre et direct au but. Bravo !",
        "Super travail, les points abordés sont rất instructifs. Hâte de voir la suite !",
        "Merci pour ce résumé complet et limpide. Un like bien mérité !",
    ],
    "pt": [
        "Vídeo excelente, explicação muito clara e direta ao ponto! Parabéns pelo trabalho.",
        "Conteúdo muito agregador, aprendi bastante aqui. Já deixei o like!",
        "Análise sensacional e super fácil de compreender. Valeu por compartilhar!",
        "Muito bem explicado, tirou várias dúvidas que eu tinha. Aguardo o próximo!",
        "Parabéns pelo canal, conteúdo de altíssimo nível. Continuem assim!",
    ],
    "ja": [
        "とても分かりやすい解説で勉強になりました！ありがとうございます。",
        "ポイントが整理されていて非常に見やすかったです。次回の動画も楽しみにしています！",
        "知りたい情報がコンパクトにまとまっていて助かりました。高評価押しました！",
        "丁寧な説明で理解が深まりました。素晴らしいコンテンツですね！",
        "すごく参考になりました！これからも応援しています。",
    ],
    "ko": [
        "핵심만 쏙쏙 짚어서 설명해주셔서 정말 유익했습니다! 감사합니다.",
        "내용이 너무 알차고 이해하기 쉽네요. 다음 영상도 기대하겠습니다!",
        "궁금했던 부분이었는데 깔끔하게 정리해주셔서 큰 도움이 되었습니다. 좋아요 누르고 가요!",
        "설명이 명확해서 귀에 쏙쏙 들어오네요. 응원합니다!",
        "좋은 정보 공유해주셔서 감사합니다. 채널 번창하세요!",
    ],
    "it": [
        "Video davvero ben fatto, spiegazione chiarissima ed efficace! Grazie mille.",
        "Ottima analisi e punti di vista molto interessanti. Mi è stato utilissimo!",
        "Contenuto di alta qualità, dritto al punto senza giri di parole. Gran lavoro!",
    ],
    "ru": [
        "Отличный разбор, все четко и по делу! Спасибо за полезный материал.",
        "Очень качественное видео, объяснено доступно и понятно. Жду продолжения!",
        "Спасибо за информативный ролик, почерпнул для себя много нового. Лайк!",
    ],
    "en": [
        "Great analysis and very well explained! Thanks for sharing.",
        "Super insightful video, really appreciate the detailed breakdown.",
        "Solid points made here. Looking forward to your next upload!",
        "Very informative content, explained in a simple and clear way.",
        "Thanks for breaking this down so clearly. High quality work!",
        "Awesome video, learned a lot from this breakdown!",
    ],
}


def generate_contextual_comment(
    video_title: str,
    excluded_comments: set[str] | None = None,
    market_timezone: str | None = None,
) -> str:
    """Choose a non-repeated, language-matched comment template."""
    clean_title = video_title.strip()

    lang_code = "en"
    if market_timezone:
        lang_config = resolve_market_language_config(market_timezone)
        lang_code = lang_config.get("lang_code", "en")
    else:
        # Fallback language detection based on video title characters
        if re.search(r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", clean_title, re.IGNORECASE):
            lang_code = "vi"
        elif re.search(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]", clean_title):
            lang_code = "ja"
        elif re.search(r"[\uac00-\ud7af]", clean_title):
            lang_code = "ko"
        elif re.search(r"[\u0400-\u04ff]", clean_title):
            lang_code = "ru"

    templates = LANGUAGE_COMMENT_TEMPLATES.get(lang_code) or LANGUAGE_COMMENT_TEMPLATES["en"]
    excluded = {item.strip().casefold() for item in (excluded_comments or set())}
    available = [item for item in templates if item.casefold() not in excluded]
    if not available:
        available = templates
    return random.choice(available) if available else ""


def _failed_comment_validation(error_code: str) -> dict[str, Any]:
    return {
        "valid": False,
        "comment": "",
        "quality_score": 0.0,
        "quality_checks": {},
        "errors": [error_code],
    }


async def _prepare_grounded_comment(
    *,
    page: Any,
    plan: dict[str, Any],
    youtube_video_id: str,
    watch_result: dict[str, Any],
    recent_comments: set[str],
) -> dict[str, Any]:
    """Resolve one video's chat and return a quality-gated comment draft."""
    resolution = trust_builder_comments.resolve_video_chat(youtube_video_id, plan)
    base_detail: dict[str, Any] = {
        "youtube_video_id": youtube_video_id,
        "linked_video_id": resolution.get("linked_video_id"),
        "chat_reused": bool(resolution.get("chat_reused")),
        "context_source": str(resolution.get("context_source") or ""),
        "prompt_version": str(resolution.get("prompt_version") or ""),
        "quality_score": 0.0,
        "quality_checks": {},
    }
    if resolution.get("status") not in {"existing_chat", "new_chat"}:
        return {
            "status": "skipped",
            "skip_reason": str(resolution.get("skip_reason") or "ambiguous_chat"),
            **base_detail,
        }

    page_context = await action_collect_video_context(
        page,
        watched_from_seconds=float(watch_result.get("first_position_seconds") or 0.0),
        watched_until_seconds=float(watch_result.get("last_position_seconds") or 0.0),
    )
    current_video_id = str(page_context.get("youtube_video_id") or "").strip()
    if current_video_id != youtube_video_id:
        return {
            "status": "skipped",
            "skip_reason": "video_id_changed_during_context_collection",
            **base_detail,
        }

    linked_video_id = resolution.get("linked_video_id")
    stored_video = db.get_video(int(linked_video_id)) if linked_video_id else None
    context = trust_builder_comments.build_context_packet(
        youtube_video_id=youtube_video_id,
        page_context=page_context,
        stored_video=stored_video,
        observed_comments=list(watch_result.get("observed_comments") or []),
    )
    base_detail["context_chars"] = int(context.get("context_chars") or 0)
    if stored_video and (stored_video.get("transcript") or stored_video.get("description")):
        base_detail["context_source"] = "stored_video"
    else:
        base_detail["context_source"] = "youtube_page"
    if not context.get("has_grounding"):
        return {
            "status": "skipped",
            "skip_reason": "grounding_context_missing",
            **base_detail,
        }

    market_language = resolve_market_language_config(
        str(plan.get("publication_timezone") or "Asia/Ho_Chi_Minh")
    ).get("lang_code", "en")
    expected_language = trust_builder_comments.detect_context_language(
        context,
        market_language=str(market_language or "en"),
    )
    prompt_text = trust_builder_comments.build_comment_prompt(
        context,
        expected_language,
        include_context=not bool(resolution.get("chat_url")),
    )
    prompt_version = str(resolution.get("prompt_version") or "")
    existing_chat_url = str(resolution.get("chat_url") or "").strip()
    if resolution.get("relationship") == "trust_created" and existing_chat_url:
        db.set_trust_video_chat_if_empty(
            youtube_video_id=youtube_video_id,
            prompt_version=prompt_version,
            chat_url=existing_chat_url,
            linked_video_id=(int(linked_video_id) if linked_video_id else None),
            context_source=str(base_detail["context_source"] or "trust_created"),
        )
    acquired = chatgpt_runtime.try_start_operation(
        "trust-builder-comment",
        prompt_version=prompt_version,
        video_id=int(linked_video_id) if linked_video_id else None,
    )
    if not acquired:
        return {
            "status": "deferred",
            "skip_reason": "chatgpt_busy",
            **base_detail,
        }

    chat_url = existing_chat_url
    try:
        if chat_url:
            response_text = await asyncio.to_thread(
                chatgpt_worker.generate_trust_builder_comment,
                chat_url,
                prompt_text,
            )
        else:
            created = await asyncio.to_thread(
                chatgpt_worker.initialize_trust_video_chat_and_generate_comment,
                prompt_version=prompt_version,
                prompt_text=prompt_text,
            )
            chat_url = str(created.get("chat_url") or "").strip()
            if chat_url:
                saved = db.set_trust_video_chat_if_empty(
                    youtube_video_id=youtube_video_id,
                    prompt_version=prompt_version,
                    chat_url=chat_url,
                    linked_video_id=(int(linked_video_id) if linked_video_id else None),
                    context_source=str(base_detail["context_source"] or "youtube_page"),
                )
                saved_url = str(saved.get("chat_url") or "").strip()
                if saved_url and saved_url != chat_url:
                    return {
                        "status": "skipped",
                        "skip_reason": "ambiguous_chat",
                        **base_detail,
                    }
                chat_url = saved_url or chat_url
            if created.get("delivery_uncertain"):
                return {
                    "status": "deferred",
                    "skip_reason": "chatgpt_delivery_uncertain",
                    **base_detail,
                }
            response_text = str(created.get("response_text") or "")

        try:
            payload = trust_builder_comments.parse_comment_response(response_text)
            validation = trust_builder_comments.validate_comment_draft(
                payload,
                context,
                expected_language=expected_language,
                recent_comments=recent_comments,
            )
        except ValueError as exc:
            validation = _failed_comment_validation(str(exc) or "invalid_json")

        if not validation.get("valid"):
            repair_prompt = trust_builder_comments.build_repair_prompt(
                list(validation.get("errors") or ["quality_gate_failed"]),
                expected_language,
            )
            repaired_text = await asyncio.to_thread(
                chatgpt_worker.generate_trust_builder_comment,
                chat_url,
                repair_prompt,
            )
            try:
                repaired_payload = trust_builder_comments.parse_comment_response(
                    repaired_text
                )
                validation = trust_builder_comments.validate_comment_draft(
                    repaired_payload,
                    context,
                    expected_language=expected_language,
                    recent_comments=recent_comments,
                )
            except ValueError as exc:
                validation = _failed_comment_validation(str(exc) or "invalid_json")
    except Exception as exc:
        logger.warning(
            "Trust Builder ChatGPT generation deferred for %s: %s",
            youtube_video_id,
            security_logging.redact_sensitive(exc),
        )
        return {
            "status": "deferred",
            "skip_reason": "chatgpt_error",
            "error_message": str(security_logging.redact_sensitive(exc)),
            **base_detail,
        }
    finally:
        chatgpt_runtime.finish_operation()

    base_detail.update(
        {
            "quality_score": float(validation.get("quality_score") or 0.0),
            "quality_checks": dict(validation.get("quality_checks") or {}),
            "chat_url": chat_url,
        }
    )
    if not validation.get("valid"):
        return {
            "status": "skipped",
            "skip_reason": "quality_gate_failed:" + ",".join(
                str(item) for item in (validation.get("errors") or [])
            ),
            **base_detail,
        }
    return {
        "status": "ready",
        "comment_text": str(validation.get("comment") or "").strip(),
        **base_detail,
    }


def validate_plan_browser_configuration(plan: dict[str, Any]) -> str:
    """Return the dedicated proxied GPM profile id or raise a safe validation error."""
    channel_db_id = int(plan.get("channel_db_id") or 0)
    channel = db.get_youtube_channel(channel_db_id) if channel_db_id else None
    profile_id = str(plan.get("gpm_profile_id") or (channel or {}).get("gpm_profile_id") or "").strip()
    if not profile_id:
        raise ValueError(
            "Kênh chưa được gán Profile GPM. Vui lòng cấu hình trong Channel Hub."
        )
    parsed = parse_profile_target(profile_id)
    if parsed.get("type") != "gpm":
        raise ValueError("Trust Builder chỉ cho phép Profile GPM chuyên dụng.")
    proxy_info = str(
        plan.get("gpm_proxy_info") or (channel or {}).get("gpm_proxy_info") or parsed.get("proxy_info") or ""
    ).strip()
    if not parse_proxy_url(proxy_info):
        raise ValueError("Profile GPM phải có proxy riêng; kết nối Direct bị từ chối.")
    for channel in db.list_youtube_channels():
        if int(channel.get("id") or 0) == channel_db_id:
            continue
        if str(channel.get("gpm_profile_id") or "").strip() == profile_id:
            raise ValueError("Profile GPM này đang được gán cho một kênh khác.")
    return profile_id


def _readiness_check(
    check_id: str,
    label: str,
    status: str,
    detail: str,
    *,
    required: bool = False,
    action: str = "",
) -> dict[str, Any]:
    return {
        "id": check_id,
        "label": label,
        "status": status,
        "detail": detail,
        "required": required,
        "action": action,
    }


def _readiness_summary(checks: list[dict[str, Any]]) -> tuple[int, list[str]]:
    weights = {"pass": 1.0, "warn": 0.5, "unknown": 0.0, "fail": 0.0}
    percentage = int(round(100 * sum(weights.get(str(item["status"]), 0.0) for item in checks) / max(1, len(checks))))
    blockers = [
        str(item["label"])
        for item in checks
        if item.get("required") and item.get("status") != "pass"
    ]
    return percentage, blockers


def _profile_baseline(profile_id: str, detail: dict[str, Any]) -> dict[str, str]:
    """Keep only stable, non-secret profile properties for drift detection."""
    return {
        "profile_id": profile_id,
        "profile_name": str(detail.get("name") or detail.get("profile_name") or "").strip(),
        "os": str(detail.get("os") or "").strip(),
        "browser_type": str(detail.get("browser_type") or detail.get("browser") or "").strip(),
        "browser_version": str(detail.get("browser_version") or "").strip(),
    }


def run_passive_readiness_check(
    plan_id: int,
    *,
    identity_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate readiness without launching or navigating a browser profile."""
    plan = db.get_channel_trust_plan(plan_id)
    if not plan:
        raise ValueError("Không tìm thấy kế hoạch readiness.")
    channel = db.get_youtube_channel(int(plan.get("channel_db_id") or 0)) or {}
    profile_id = str(channel.get("gpm_profile_id") or "").strip()
    proxy_info = str(channel.get("gpm_proxy_info") or "").strip()
    checks: list[dict[str, Any]] = []
    checks.append(_readiness_check(
        "profile_assigned", "Đã gán Profile GPM", "pass" if profile_id else "fail",
        "Kênh đã có profile chuyên dụng." if profile_id else "Chưa gán Profile GPM cho kênh.",
        required=True, action="Cấu hình profile trong Channel Hub",
    ))

    parsed: dict[str, Any] = {}
    if profile_id:
        try:
            parsed = parse_profile_target(profile_id)
        except Exception:
            parsed = {}
    checks.append(_readiness_check(
        "gpm_only", "Profile chuyên dụng", "pass" if parsed.get("type") == "gpm" else "fail",
        "Đang dùng GPM profile." if parsed.get("type") == "gpm" else "Chỉ chấp nhận GPM profile chuyên dụng.",
        required=True,
    ))
    checks.append(_readiness_check(
        "proxy_isolation", "Proxy riêng", "pass" if parse_proxy_url(proxy_info) else "fail",
        "Proxy đã được cấu hình và giữ kín." if parse_proxy_url(proxy_info) else "Thiếu proxy hợp lệ; hệ thống sẽ fail closed.",
        required=True, action="Cấu hình proxy riêng trong Channel Hub",
    ))
    duplicate = False
    if profile_id:
        duplicate = any(
            int(item.get("id") or 0) != int(channel.get("id") or 0)
            and str(item.get("gpm_profile_id") or "").strip() == profile_id
            for item in db.list_youtube_channels()
        )
    checks.append(_readiness_check(
        "exclusive_mapping", "Ánh xạ 1 kênh / 1 profile", "fail" if duplicate else ("pass" if profile_id else "unknown"),
        "Profile không bị dùng chung." if profile_id and not duplicate else ("Profile đang được gán cho kênh khác." if duplicate else "Chưa thể kiểm tra khi thiếu profile."),
        required=True,
    ))

    profile_detail: dict[str, Any] = {}
    profile_error = ""
    if profile_id and parsed.get("type") == "gpm":
        try:
            profile_detail = get_gpm_profile_detail(profile_id)
        except Exception as exc:
            profile_error = security_logging.redact_sensitive(exc)
    checks.append(_readiness_check(
        "profile_exists", "Profile tồn tại trong GPM", "pass" if profile_detail else "unknown",
        "GPM API đã xác nhận profile." if profile_detail else (profile_error or "Chưa thể xác nhận profile qua GPM API."),
        required=True, action="Mở GPM và kiểm tra dịch vụ",
    ))

    runtime = inspect_profile_browser_readiness(profile_id) if profile_id else {}
    runtime_status = "warn" if runtime.get("busy") or runtime.get("requires_user_action") else ("pass" if profile_id else "unknown")
    checks.append(_readiness_check(
        "runtime_state", "Trạng thái browser", runtime_status,
        "Profile đang bận hoặc cần người dùng xử lý." if runtime_status == "warn" else (f"Trạng thái: {runtime.get('state', 'closed')}." if profile_id else "Chưa có profile."),
        action="Đóng tác vụ đang dùng profile rồi kiểm tra lại",
    ))

    current_baseline = _profile_baseline(profile_id, profile_detail) if profile_detail else {}
    saved_baseline = plan.get("profile_baseline") or {}
    comparable_keys = ("profile_id", "os", "browser_type", "browser_version")
    drifted = bool(saved_baseline and current_baseline) and any(
        str(saved_baseline.get(key) or "") != str(current_baseline.get(key) or "")
        for key in comparable_keys
        if saved_baseline.get(key) or current_baseline.get(key)
    )
    baseline_status = "fail" if drifted else ("pass" if current_baseline else "unknown")
    checks.append(_readiness_check(
        "profile_baseline", "Baseline profile", baseline_status,
        "Phát hiện thay đổi thuộc tính profile." if drifted else ("Baseline ổn định hoặc vừa được ghi nhận." if baseline_status == "pass" else "Chưa thể ghi nhận baseline."),
        required=True, action="Xác nhận thay đổi profile trước khi tiếp tục",
    ))

    profile_pct, profile_blockers = _readiness_summary(checks)
    profile_snapshot = {
        "checks": checks,
        "percentage": profile_pct,
        "blockers": profile_blockers,
        "checked_at": db.utc_now(),
        "passive": True,
    }

    channel_checks: list[dict[str, Any]] = []
    channel_checks.append(_readiness_check(
        "channel_record", "Kênh đã kết nối", "pass" if channel.get("channel_id") else "fail",
        "Đã có bản ghi kênh YouTube." if channel.get("channel_id") else "Không tìm thấy Channel ID.",
        required=True,
    ))
    comment_enabled = int(plan.get("daily_comment_target") or 0) > 0
    mapped_prompts = trust_builder_comments.prompt_versions_for_channel(
        str(plan.get("youtube_channel_ucid") or channel.get("channel_id") or "")
    )
    prompt_mapping_ok = not comment_enabled or len(mapped_prompts) == 1
    mapping_detail = "Comment tự động đang tắt."
    if comment_enabled:
        if len(mapped_prompts) == 1:
            mapping_detail = f"Đã map prompt: {mapped_prompts[0]}."
        elif mapped_prompts:
            mapping_detail = "Có nhiều prompt cùng map vào kênh; không thể chọn an toàn."
        else:
            mapping_detail = "Không có prompt nào map đúng Channel ID này."
    channel_checks.append(_readiness_check(
        "comment_prompt_mapping",
        "Prompt riêng cho Trust Builder",
        "pass" if prompt_mapping_ok else "fail",
        mapping_detail,
        required=comment_enabled,
        action="Map đúng một prompt_version vào Channel ID",
    ))
    project_ok = not comment_enabled
    project_detail = "Comment tự động đang tắt."
    if comment_enabled and len(mapped_prompts) == 1:
        try:
            chatgpt_worker.get_chatgpt_project_url(mapped_prompts[0])
            project_ok = True
            project_detail = "Prompt đã có ChatGPT Project hợp lệ."
        except Exception as exc:
            project_detail = str(security_logging.redact_sensitive(exc))
    elif comment_enabled:
        project_detail = "Chưa thể xác minh Project khi ánh xạ prompt chưa duy nhất."
    channel_checks.append(_readiness_check(
        "comment_chatgpt_project",
        "ChatGPT Project cho comment",
        "pass" if project_ok else "fail",
        project_detail,
        required=comment_enabled,
        action="Cấu hình ChatGPT Project URL cho prompt đã map",
    ))
    branding = plan.get("branding_checklist") or {}
    for field, label in (("avatar", "Ảnh đại diện"), ("banner", "Ảnh bìa"), ("about", "Mô tả kênh"), ("handle", "Handle")):
        value = branding.get(field)
        status = "pass" if value is True else ("warn" if value is False else "unknown")
        channel_checks.append(_readiness_check(
            f"branding_{field}", label, status,
            "Đã xác minh." if status == "pass" else ("Chưa hoàn thiện." if status == "warn" else "Chưa kiểm tra tương tác."),
            action="Chạy kiểm tra tương tác",
        ))
    feature_level = str(branding.get("feature_level") or "unknown").lower()
    feature_status = "pass" if feature_level in {"intermediate", "advanced"} else ("warn" if feature_level == "standard" else "unknown")
    channel_checks.append(_readiness_check(
        "feature_eligibility", "Cấp tính năng", feature_status,
        f"Mức đã xác minh: {feature_level}." if feature_level != "unknown" else "Chưa xác minh cấp tính năng.",
        action="Chạy kiểm tra tương tác",
    ))

    previous_identity = next(
        (item for item in (plan.get("channel_readiness") or {}).get("checks", []) if item.get("id") == "studio_identity"),
        None,
    )
    if identity_result is not None:
        verified = bool(identity_result.get("identity_verified"))
        identity_check = _readiness_check(
            "studio_identity", "Đúng tài khoản YouTube Studio", "pass" if verified else "fail",
            str(identity_result.get("message") or ("Đã đối chiếu Channel ID." if verified else "Không thể đối chiếu Channel ID.")),
            required=True, action="Đăng nhập đúng kênh trong GPM profile",
        )
    elif previous_identity:
        identity_check = dict(previous_identity)
    else:
        identity_check = _readiness_check(
            "studio_identity", "Đúng tài khoản YouTube Studio", "unknown",
            "Cần kiểm tra tương tác để đối chiếu Channel ID.", required=True,
            action="Chạy kiểm tra tương tác",
        )
    channel_checks.append(identity_check)
    channel_pct, channel_blockers = _readiness_summary(channel_checks)
    channel_snapshot = {
        "checks": channel_checks,
        "percentage": channel_pct,
        "blockers": channel_blockers,
        "checked_at": db.utc_now(),
    }
    all_blockers = profile_blockers + channel_blockers
    state = "ready" if not all_blockers and profile_pct >= 70 and channel_pct >= 70 else "needs_attention"
    baseline_to_store = saved_baseline or current_baseline
    updated = db.update_channel_trust_plan(
        plan_id,
        mode="guided",
        requires_review=False,
        profile_readiness=profile_snapshot,
        channel_readiness=channel_snapshot,
        profile_readiness_pct=profile_pct,
        channel_readiness_pct=channel_pct,
        readiness_state=state,
        profile_baseline=baseline_to_store,
        last_readiness_check_at=db.utc_now(),
        trust_score_estimated=0,
    )
    return {
        "state": state,
        "profile": profile_snapshot,
        "channel": channel_snapshot,
        "blockers": all_blockers,
        "plan": updated,
    }


async def run_interactive_readiness_check(plan_id: int) -> dict[str, Any]:
    """Run user-requested Studio checks inside the assigned GPM profile."""
    plan = db.get_channel_trust_plan(plan_id)
    if not plan:
        raise ValueError("Không tìm thấy kế hoạch readiness.")
    profile_id = validate_plan_browser_configuration(plan)
    channel_id = str(plan.get("youtube_channel_ucid") or "").strip()
    identity = await verify_youtube_login(
        profile_id,
        expected_channel_id=channel_id,
    )
    if identity.get("identity_verified"):
        await audit_channel_branding_for_plan(plan_id)
        await audit_feature_eligibility_for_plan(plan_id)
    return run_passive_readiness_check(plan_id, identity_result=identity)


def create_guided_readiness_session(plan_id: int) -> dict[str, Any]:
    """Create a human-operated research checklist; it performs no engagement."""
    plan = db.get_channel_trust_plan(plan_id)
    if not plan:
        raise ValueError("Không tìm thấy kế hoạch readiness.")
    topics = [str(item).strip() for item in (plan.get("niche_keywords") or []) if str(item).strip()]
    sources = [str(item).strip() for item in (plan.get("approved_sources") or []) if str(item).strip()]
    agenda = {
        "notice": "Bạn tự thao tác trong browser; hệ thống không search, xem, cuộn hay tương tác thay bạn.",
        "topics": topics[:5],
        "approved_sources": sources[:10],
        "steps": [
            {"id": "google_search", "label": "Tự tìm kiếm chủ đề trên Google", "required": True},
            {"id": "web_reading", "label": "Tự đọc nguồn đã duyệt", "required": True},
            {"id": "youtube_research", "label": "Tự nghiên cứu YouTube, không ép tương tác", "required": True},
            {"id": "notes", "label": "Ghi lại insight hữu ích", "required": False},
        ],
    }
    return db.create_trust_guided_session(plan_id, agenda)


def get_active_plan_job(plan_id: int) -> dict[str, Any] | None:
    for job in db.list_active_system_jobs(TRUST_JOB_TYPE):
        if int((job.get("payload") or {}).get("plan_id") or 0) == plan_id:
            return job
    return None


def request_cancel_plan_jobs(plan_id: int) -> int:
    canceled = 0
    for job in db.list_active_system_jobs(TRUST_JOB_TYPE):
        if int((job.get("payload") or {}).get("plan_id") or 0) != plan_id:
            continue
        db.request_cancel_system_job(str(job["id"]))
        canceled += 1
    return canceled


def _job_cancel_requested(job_id: str) -> bool:
    if not job_id:
        return False
    job = db.get_system_job(job_id)
    return not job or bool(job.get("cancel_requested"))


def _recent_session_context(plan_id: int) -> tuple[set[str], set[str]]:
    video_ids: set[str] = set()
    comments: set[str] = set()
    for log in db.list_trust_activity_logs(plan_id, limit=200):
        match = re.search(
            r"[?&]v=([a-zA-Z0-9_-]+)",
            str(log.get("target_url") or ""),
        )
        if match:
            video_ids.add(match.group(1))
        comment_text = str((log.get("detail_json") or {}).get("comment_text") or "").strip()
        if comment_text:
            comments.add(comment_text)
    return video_ids, comments


async def run_warmup_session(
    plan_id: int,
    *,
    job_id: str = "",
    require_active: bool = False,
) -> dict[str, Any]:
    """Run one automated warm-up session inside the channel's GPM profile."""
    lock = await _get_plan_lock(plan_id)
    if lock.locked():
        logger.warning("Session cho Plan ID %d đang chạy, bỏ qua yêu cầu trùng lặp.", plan_id)
        return {
            "success": False,
            "skipped": True,
            "message": "Session cho kênh này đang được thực thi.",
        }

    async with lock:
        plan = db.get_channel_trust_plan(plan_id)
        if not plan:
            return {"success": False, "message": f"Không tìm thấy Trust Plan ID {plan_id}."}
        if require_active and plan.get("status") != "active":
            return {
                "success": False,
                "canceled": True,
                "message": "Plan không còn ở trạng thái active.",
            }

        try:
            profile_id = validate_plan_browser_configuration(plan)
        except ValueError as exc:
            message = str(exc)
            db.update_channel_trust_plan(
                plan_id,
                error_message=message,
                status="error" if require_active else plan.get("status", "draft"),
            )
            return {"success": False, "message": message}

        if is_profile_browser_busy(profile_id):
            logger.info("Profile GPM đang bận tác vụ khác. Hoãn Plan ID %d.", plan_id)
            return {
                "success": False,
                "skipped": True,
                "retryable": True,
                "message": "Profile trình duyệt đang bận tác vụ khác.",
            }

        timezone_name = str(plan.get("publication_timezone") or "Asia/Ho_Chi_Minh")
        daily_stats = db.get_trust_daily_activity_stats(plan_id, timezone_name)
        work_state = get_daily_work_state(plan, daily_stats)
        if work_state["daily_complete"]:
            return {
                "success": True,
                "skipped": True,
                "quota_reached": True,
                "message": "Đã đạt quota Trust Builder hôm nay.",
            }

        keywords = [k.strip() for k in (plan.get("niche_keywords") or []) if k.strip()]
        target_channels = [c.strip() for c in (plan.get("target_channels") or []) if c.strip()]
        if work_state["needs_search"] and not keywords:
            if timezone_name == "Asia/Ho_Chi_Minh":
                keywords = ["công nghệ", "tin tức xu hướng", "kiến thức thú vị"]
            elif not target_channels:
                logger.info(
                    "Kế hoạch nuôi kênh %s chưa cấu hình từ khóa ngách cho thị trường %s. Bỏ qua phiên tìm kiếm.",
                    plan_id,
                    timezone_name,
                )
                return {
                    "success": True,
                    "skipped": True,
                    "message": f"Kênh chưa có từ khóa ngách cho thị trường {timezone_name}. Vui lòng cấu hình từ khóa ngách.",
                }

        selected_keyword = random.choice(keywords) if keywords else ""
        if target_channels and (not selected_keyword or random.random() < 0.60):
            selected_target_channel = random.choice(target_channels)
            if not selected_keyword:
                selected_keyword = selected_target_channel
        else:
            selected_target_channel = ""
        warmup_phase = str(plan.get("warmup_phase") or "phase_1_consumer")
        excluded_video_ids, used_comments = _recent_session_context(plan_id)

        def should_cancel() -> bool:
            if _job_cancel_requested(job_id):
                return True
            if not require_active:
                return False
            current_plan = db.get_channel_trust_plan(plan_id)
            return not current_plan or current_plan.get("status") != "active"

        session_result = {
            "session_mode": (
                "search_watch"
                if work_state["needs_search"]
                else "watch_only"
                if work_state["needs_watch"]
                else "engagement_retry"
            ),
            "keyword": selected_keyword,
            "target_channel": selected_target_channel,
            "searched": False,
            "watched": False,
            "liked": False,
            "commented": False,
            "subscribed": False,
            "video_url": "",
            "video_title": "",
        }

        try:
            if should_cancel():
                raise asyncio.CancelledError
            async with channel_browser_session(profile_id) as (context, _browser, _profile_meta):
                page = await context.new_page()
                preserve_page = True
                try:
                    if work_state["needs_search"]:
                        pick_res = await action_search_and_pick_video(
                            page,
                            keyword=selected_keyword,
                            target_channel=selected_target_channel,
                            excluded_video_ids=excluded_video_ids,
                        )
                    else:
                        pick_res = await action_browse_and_pick_video(
                            page,
                            target_channel=selected_target_channel,
                            excluded_video_ids=excluded_video_ids,
                        )
                    video_url = pick_res.get("url", "")
                    video_title = pick_res.get("title", "")
                    try:
                        youtube_video_id = extract_youtube_video_id(video_url)
                    except ValueError as exc:
                        raise RuntimeError(
                            "Không thể xác định YouTube video ID từ video đã chọn."
                        ) from exc
                    session_result["video_url"] = video_url
                    session_result["video_title"] = video_title
                    session_result["youtube_video_id"] = youtube_video_id
                    if work_state["needs_search"]:
                        session_result["searched"] = True
                        db.create_trust_activity_log(
                            plan_id=plan_id,
                            activity_type="search",
                            target_url=video_url,
                            target_title=video_title,
                            detail_json={"keyword": selected_keyword, "matched_channel": pick_res.get("channel", "")},
                            success=True,
                        )

                    if should_cancel():
                        raise asyncio.CancelledError
                    count_as_watch = bool(work_state["needs_watch"])
                    min_watch_minutes = int(plan.get("min_watch_minutes") or 10)
                    min_watch_sec = float(min_watch_minutes * 60) if count_as_watch else 30.0
                    max_watch_sec = max(min_watch_sec, 1200.0) if count_as_watch else 60.0
                    watch_res = await action_watch_video(
                        page,
                        video_url=video_url,
                        min_pct=60.0 if count_as_watch else 5.0,
                        max_pct=90.0 if count_as_watch else 15.0,
                        min_watch_seconds=min_watch_sec,
                        max_watch_seconds=max_watch_sec,
                        cancel_check=should_cancel,
                    )
                    observed_video_id = str(
                        watch_res.get("youtube_video_id")
                        or await action_get_current_youtube_video_id(page)
                    ).strip()
                    if observed_video_id != youtube_video_id:
                        raise RuntimeError(
                            "YouTube video ID trên trang không khớp video đã chọn; dừng tương tác."
                        )
                    session_result["watched"] = count_as_watch

                    db.create_trust_activity_log(
                        plan_id=plan_id,
                        activity_type="watch" if count_as_watch else "engagement_preview",
                        target_url=video_url,
                        target_title=video_title,
                        duration_seconds=watch_res.get("watched_seconds", 0.0),
                        detail_json={
                            "youtube_video_id": youtube_video_id,
                            "total_duration": watch_res.get("total_duration", 0.0),
                            "retention_pct": watch_res.get("retention_percentage", 0.0),
                        },
                        success=True,
                    )

                    # Safety Shield Gatekeeper: Validate safety before any social engagement
                    is_safe_engage, engage_reason = safety.is_safe_for_interaction(
                        title=video_title,
                        channel_name=pick_res.get("channel", ""),
                        channel_url=video_url,
                        channel_handle=pick_res.get("channel", ""),
                    )
                    if not is_safe_engage:
                        logger.warning("SAFETY SHIELD: Hủy tương tác Like/Comment/Sub trên video '%s' do vi phạm: %s", video_title, engage_reason)
                        db.create_trust_activity_log(
                            plan_id=plan_id,
                            activity_type="safety_shield",
                            target_url=video_url,
                            target_title=video_title,
                            error_message=f"Bỏ qua tương tác do vi phạm an toàn: {engage_reason}",
                            success=False,
                        )

                    async def _maybe_like() -> None:
                        cur_stats = db.get_trust_daily_activity_stats(plan_id, timezone_name)
                        if warmup_phase == "phase_2_engage" and is_safe_engage and not should_cancel():
                            daily_like_target = int(plan.get("daily_like_target") or 0)
                            if cur_stats.get("like_count", 0) < daily_like_target and work_state["pending"]["like"]:
                                like_status = await action_like_video(page)
                                like_result = _record_engagement_result(
                                    plan_id=plan_id,
                                    action="like",
                                    result=like_status,
                                    target_url=video_url,
                                    target_title=video_title,
                                )
                                session_result["like_status"] = like_result["status"]
                                session_result["like_reason_code"] = like_result["reason_code"]
                                if like_result["status"] == ACTION_PERFORMED:
                                    session_result["liked"] = True

                    like_before_comment = random.random() < 0.55
                    if like_before_comment:
                        await _maybe_like()

                    daily_stats = db.get_trust_daily_activity_stats(plan_id, timezone_name)
                    persona = str(plan.get("schedule_persona") or "circadian_standard")
                    can_comment = not require_active or is_engagement_action_favorable("comment", persona, timezone_name)
                    if warmup_phase == "phase_2_engage" and is_safe_engage and can_comment and not should_cancel():
                        daily_comment_target = int(plan.get("daily_comment_target") or 0)
                        if daily_stats.get("comment_count", 0) < daily_comment_target and work_state["pending"]["comment"]:
                            prepared_comment = await _prepare_grounded_comment(
                                page=page,
                                plan=plan,
                                youtube_video_id=youtube_video_id,
                                watch_result=watch_res,
                                recent_comments=used_comments,
                            )
                            comment_detail = {
                                key: prepared_comment.get(key)
                                for key in (
                                    "youtube_video_id",
                                    "linked_video_id",
                                    "chat_reused",
                                    "context_source",
                                    "prompt_version",
                                    "quality_score",
                                    "quality_checks",
                                    "context_chars",
                                )
                            }
                            if prepared_comment.get("status") != "ready":
                                skip_reason = str(
                                    prepared_comment.get("skip_reason")
                                    or "comment_not_ready"
                                )
                                activity_type = (
                                    "comment_deferred"
                                    if prepared_comment.get("status") == "deferred"
                                    else "comment_skipped"
                                )
                                db.create_trust_activity_log(
                                    plan_id=plan_id,
                                    activity_type=activity_type,
                                    target_url=video_url,
                                    target_title=video_title,
                                    detail_json={
                                        **comment_detail,
                                        "skip_reason": skip_reason,
                                    },
                                    success=False,
                                    error_message=str(
                                        prepared_comment.get("error_message")
                                        or skip_reason
                                    ),
                                )
                                session_result["comment_status"] = activity_type
                                session_result["comment_reason_code"] = skip_reason
                                session_result.update(comment_detail)
                            else:
                                comment_text = str(
                                    prepared_comment.get("comment_text") or ""
                                ).strip()
                                current_video_id = await action_get_current_youtube_video_id(
                                    page
                                )
                                if current_video_id != youtube_video_id:
                                    skip_reason = "video_id_changed_before_submit"
                                    db.create_trust_activity_log(
                                        plan_id=plan_id,
                                        activity_type="comment_skipped",
                                        target_url=video_url,
                                        target_title=video_title,
                                        detail_json={
                                            **comment_detail,
                                            "skip_reason": skip_reason,
                                        },
                                        success=False,
                                        error_message=skip_reason,
                                    )
                                    session_result["comment_status"] = "comment_skipped"
                                    session_result["comment_reason_code"] = skip_reason
                                    session_result.update(comment_detail)
                                else:
                                    raw_comment_result = await action_comment_video(
                                        page, comment_text
                                    )
                                    comment_result = _record_engagement_result(
                                        plan_id=plan_id,
                                        action="comment",
                                        result=raw_comment_result,
                                        target_url=video_url,
                                        target_title=video_title,
                                        extra_detail={
                                            **comment_detail,
                                            "comment_text": comment_text,
                                        },
                                    )
                                    session_result.update(comment_detail)
                                    session_result["comment_text"] = comment_text
                                    session_result["comment_status"] = comment_result["status"]
                                    session_result["comment_reason_code"] = comment_result["reason_code"]
                                    if comment_result["status"] == ACTION_PERFORMED:
                                        session_result["commented"] = True
                                        used_comments.add(comment_text)

                    if not like_before_comment:
                        await _maybe_like()

                    daily_stats = db.get_trust_daily_activity_stats(plan_id, timezone_name)
                    can_sub = not require_active or is_engagement_action_favorable("subscribe", persona, timezone_name)
                    if warmup_phase == "phase_2_engage" and is_safe_engage and can_sub and not should_cancel():
                        daily_sub_target = int(plan.get("daily_subscribe_target") or 0)
                        if daily_stats.get("subscribe_count", 0) < daily_sub_target and work_state["pending"]["subscribe"]:
                            raw_subscribe_result = await action_subscribe_channel(page)
                            subscribe_result = _record_engagement_result(
                                plan_id=plan_id,
                                action="subscribe",
                                result=raw_subscribe_result,
                                target_url=video_url,
                                target_title=video_title,
                            )
                            session_result["subscribe_status"] = subscribe_result["status"]
                            session_result["subscribe_reason_code"] = subscribe_result["reason_code"]
                            if subscribe_result["status"] == ACTION_PERFORMED:
                                session_result["subscribed"] = True

                    # Occasional organic trailing browse (scroll sidebar / stay briefly) before closing tab
                    if not hb._is_mock_object(page) and not should_cancel() and random.random() < 0.35:
                        try:
                            await hb.async_active_dwell(
                                page,
                                8.0,
                                22.0,
                                cancel_check=should_cancel,
                                allow_scroll=True,
                            )
                        except Exception:
                            pass

                    preserve_page = False
                finally:
                    await cleanup_owned_page(context, page, preserve=preserve_page)

            stats = db.get_trust_activity_stats(plan_id)
            updated_score = calculate_trust_score(plan, stats)
            next_phase = warmup_phase
            next_status = str(plan.get("status") or "draft")
            phase_started_at = str(plan.get("phase_started_at") or "")
            if warmup_phase in {"idle", "phase_1_consumer"}:
                if stats.get("watch_count", 0) >= 10 and stats.get("search_count", 0) >= 6:
                    next_phase = "phase_2_engage"
                    phase_started_at = db.utc_now()
            elif warmup_phase == "phase_2_engage":
                if updated_score >= 70 and engagement_requirements_met(plan, stats):
                    next_phase = "phase_3_ready"
                    next_status = "completed"
                    phase_started_at = db.utc_now()

            attempted_statuses = [
                str(session_result.get(f"{action}_status") or "")
                for action in ENGAGEMENT_ACTIONS
                if session_result.get(f"{action}_status")
            ]
            partial_success = any(status != ACTION_PERFORMED for status in attempted_statuses)
            post_daily_stats = db.get_trust_daily_activity_stats(plan_id, timezone_name)
            post_work_state = get_daily_work_state({**plan, "warmup_phase": next_phase}, post_daily_stats)
            db.update_channel_trust_plan(
                plan_id=plan_id,
                total_videos_watched=stats.get("watch_count", 0),
                total_searches=stats.get("search_count", 0),
                total_likes=stats.get("like_count", 0),
                total_comments=stats.get("comment_count", 0),
                total_subscriptions=stats.get("subscribe_count", 0),
                trust_score_estimated=updated_score,
                warmup_phase=next_phase,
                phase_started_at=phase_started_at,
                status=next_status,
                last_session_at=db.utc_now(),
                error_message=(
                    "Một số hành động tương tác chưa được YouTube xác nhận. Xem Nhật ký hoạt động."
                    if partial_success
                    else ""
                ),
            )

            logger.info(
                "Hoàn thành session Trust Builder cho Plan ID %d. Readiness: %d/100",
                plan_id,
                updated_score,
            )
            return {
                "success": True,
                "plan_id": plan_id,
                "trust_score": updated_score,
                "warmup_phase": next_phase,
                "details": session_result,
                "partial_success": partial_success,
                "retryable_engagement": partial_success and post_work_state["engagement_pending"],
            }
        except asyncio.CancelledError:
            logger.info("Session Trust Builder Plan ID %d đã dừng tại checkpoint.", plan_id)
            return {"success": False, "canceled": True, "message": "Session đã được dừng."}
        except Exception as exc:
            safe_error = security_logging.redact_sensitive(exc)
            logger.error(
                "Lỗi khi chạy Trust Builder session (Plan ID %d): %s",
                plan_id,
                safe_error,
            )
            if db.get_channel_trust_plan(plan_id):
                db.update_channel_trust_plan(plan_id, error_message=safe_error)
                db.create_trust_activity_log(
                    plan_id=plan_id,
                    activity_type="error",
                    error_message=safe_error,
                    success=False,
                )
            return {"success": False, "message": f"Lỗi session: {safe_error}"}


async def audit_channel_branding_for_plan(plan_id: int) -> dict[str, Any]:
    """Run a branding audit for the channel via GPM browser session."""
    plan = db.get_channel_trust_plan(plan_id)
    if not plan:
        return {"success": False, "message": f"Không tìm thấy Plan ID {plan_id}."}

    try:
        profile_id = validate_plan_browser_configuration(plan)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}

    channel_ucid = str(plan.get("youtube_channel_ucid") or plan.get("channel_id") or "").strip()

    try:
        async with channel_browser_session(profile_id) as (context, _browser, _profile_meta):
            page = await context.new_page()
            preserve_page = True
            try:
                checklist = await action_audit_channel_branding(page, channel_id=channel_ucid)
                preserve_page = False
            finally:
                await cleanup_owned_page(context, page, preserve=preserve_page)

        stats = db.get_trust_activity_stats(plan_id)
        plan["branding_checklist"] = checklist
        new_score = calculate_trust_score(plan, stats)
        db.update_channel_trust_plan(
            plan_id=plan_id,
            branding_checklist=checklist,
            trust_score_estimated=new_score,
        )

        db.create_trust_activity_log(
            plan_id=plan_id,
            activity_type="branding_audit",
            detail_json=checklist,
            success=True,
        )

        return {
            "success": True,
            "checklist": checklist,
            "trust_score": new_score,
        }
    except Exception as exc:
        safe_error = security_logging.redact_sensitive(exc)
        logger.error("Lỗi khi Audit Branding kênh: %s", safe_error)
        return {"success": False, "message": f"Không thể audit kênh: {safe_error}"}


async def audit_feature_eligibility_for_plan(plan_id: int) -> dict[str, Any]:
    plan = db.get_channel_trust_plan(plan_id)
    if not plan:
        return {"success": False, "message": f"Không tìm thấy Plan ID {plan_id}."}
    try:
        profile_id = validate_plan_browser_configuration(plan)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}

    channel_ucid = str(plan.get("youtube_channel_ucid") or "").strip()
    try:
        async with channel_browser_session(profile_id) as (context, _browser, _profile_meta):
            page = await context.new_page()
            preserve_page = True
            try:
                feature_result = await action_audit_feature_eligibility(
                    page,
                    channel_id=channel_ucid,
                )
                preserve_page = False
            finally:
                await cleanup_owned_page(context, page, preserve=preserve_page)

        checklist = dict(plan.get("branding_checklist") or {})
        checklist["feature_level"] = feature_result.get("feature_level", "unknown")
        stats = db.get_trust_activity_stats(plan_id)
        plan["branding_checklist"] = checklist
        new_score = calculate_trust_score(plan, stats)
        updated = db.update_channel_trust_plan(
            plan_id,
            branding_checklist=checklist,
            trust_score_estimated=new_score,
        )
        db.create_trust_activity_log(
            plan_id=plan_id,
            activity_type="feature_audit",
            detail_json=feature_result,
            success=bool(feature_result.get("verified")),
        )
        return {
            "success": True,
            "verified": bool(feature_result.get("verified")),
            "feature_level": checklist["feature_level"],
            "trust_score": new_score,
            "plan": updated,
        }
    except Exception as exc:
        safe_error = security_logging.redact_sensitive(exc)
        logger.error("Lỗi khi Audit Feature Eligibility: %s", safe_error)
        return {"success": False, "message": f"Không thể kiểm tra tính năng: {safe_error}"}
