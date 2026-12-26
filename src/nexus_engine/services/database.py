import sqlite3
import datetime
import json
import os
import re
import unicodedata
import urllib.parse
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nexus_engine.paths import DATA_DIR
from nexus_engine.services.facebook_schedule_policy import (
    META_MAX_SCHEDULE_AHEAD_DAYS,
    META_MIN_SCHEDULE_LEAD_MINUTES,
    MetaScheduleCapacityError,
    meta_schedule_window_epochs,
)

# Fix the path to point correctly from where the app runs
# Since main.py is run from the project root usually, we can resolve relative to this file
_HERE = Path(__file__).resolve()
PROJECT_ROOT = _HERE.parent.parent.parent.parent
DB_PATH = Path(
    os.environ.get("NEXUS_DB_PATH")
    or os.environ.get("AUTO_YT_DB_PATH")
    or DATA_DIR / "database.db"
)
TTS_V2_BACKUP_SUFFIX = ".pre_tts_v2.bak"
NULLABLE_PUBLICATION_CHANNEL_BACKUP_SUFFIX = ".pre_nullable_publication_channel.bak"
TRUST_READINESS_V1_MIGRATION = "trust_readiness_v1"
TRUST_AUTOMATION_RESTORE_V1_MIGRATION = "trust_automation_restore_v1"
NICHE_LEGACY_REMOVAL_V1_MIGRATION = "niche_legacy_removal_v1"
NICHE_SINGLE_FORMAT_V1_MIGRATION = "niche_single_format_v1"

VIDEO_STATUS_ACTIVE = "active"
VIDEO_STATUS_ERROR = "error"
VIDEO_STATUSES = {VIDEO_STATUS_ACTIVE, VIDEO_STATUS_ERROR}
VIDEO_SOURCE_GENERATED = "generated"
VIDEO_SOURCE_COMMENT_IMPORT = "comment_import"

RENDER_ENGINE_GOOGLE_FLOW = "google_flow"
RENDER_ENGINE_MUSE_AI = "muse_ai"
RENDER_ENGINE_STOCK_VIDEO = "stock_video"
RENDER_ENGINE_DRAFT = "draft"
RENDER_ENGINES = {
    RENDER_ENGINE_GOOGLE_FLOW,
    RENDER_ENGINE_MUSE_AI,
    RENDER_ENGINE_STOCK_VIDEO,
    RENDER_ENGINE_DRAFT,
}

RENDER_ENGINE_CONFIG = {
    RENDER_ENGINE_GOOGLE_FLOW: {
        "engine": "google_flow",
        "label": "Google Flow",
        "icon": "⚡",
        "color": "#38bdf8",
        "bg": "rgba(56, 189, 248, 0.15)",
        "border": "#38bdf8",
    },
    RENDER_ENGINE_MUSE_AI: {
        "engine": "muse_ai",
        "label": "Muse AI",
        "icon": "🎬",
        "color": "#c084fc",
        "bg": "rgba(192, 132, 252, 0.15)",
        "border": "#c084fc",
    },
    RENDER_ENGINE_STOCK_VIDEO: {
        "engine": "stock_video",
        "label": "Video có sẵn",
        "icon": "🎞️",
        "color": "#fbbf24",
        "bg": "rgba(251, 191, 36, 0.15)",
        "border": "#fbbf24",
    },
    RENDER_ENGINE_DRAFT: {
        "engine": "draft",
        "label": "Kịch bản gốc",
        "icon": "📝",
        "color": "#9ca3af",
        "bg": "rgba(156, 163, 175, 0.15)",
        "border": "#9ca3af",
    },
}

GENERATED_TITLE_LABELS = {"TIEU DE", "TIEU DE VIDEO"}
GENERATED_DESCRIPTION_LABELS = {"MO TA", "MO TA VIDEO", "MO TA VIDEO CHAPTERS"}
METADATA_FIELD_LABELS = GENERATED_TITLE_LABELS | GENERATED_DESCRIPTION_LABELS | {
    "URL SLUG",
    "SLUG",
    "HASHTAG",
    "HASHTAGS",
    "TAG",
    "TAGS",
    "THE TU KHOA",
    "THE",
    "BINH LUAN GHIM",
    "PINNED COMMENT",
    "PINNED_COMMENT",
    "CAU HOI",
    "CAU HOI KHAN GIA",
    "DAP AN DUNG",
    "CAU TRA LOI DUNG",
    "GIAI THICH",
    "QUIZ",
    "CHAPTER",
    "CHAPTERS",
}
METADATA_SECTION_PATTERN = re.compile(
    r"### \[(?:METADATA & QUIZ|METADATA)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
TITLE_SECTION_PATTERN = re.compile(
    r"### \[(?:TIÊU ĐỀ|TITLE|TIÊU ĐỀ VIDEO)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
SLUG_SECTION_PATTERN = re.compile(
    r"### \[(?:SLUG|URL SLUG)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
DESCRIPTION_SECTION_PATTERN = re.compile(
    r"### \[(?:MÔ TẢ|DESCRIPTION|MÔ TẢ VIDEO)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
HASHTAGS_SECTION_PATTERN = re.compile(
    r"### \[(?:HASHTAGS|HASHTAG)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
TAGS_SECTION_PATTERN = re.compile(
    r"### \[(?:TAGS|TAG|THẺ TỪ KHÓA|THE TU KHOA|THẺ)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
PINNED_COMMENT_SECTION_PATTERN = re.compile(
    r"### \[(?:BÌNH LUẬN GHIM|PINNED COMMENT|PINNED_COMMENT)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
QUIZ_SECTION_PATTERN = re.compile(
    r"### \[(?:QUIZ|QUIZ TƯƠNG TÁC)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
CHAPTERS_SECTION_PATTERN = re.compile(
    r"### \[(?:CHAPTERS|PHÂN ĐOẠN|CHAPTER)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL,
)
THUMBNAIL_TEXT_SECTION_PATTERN = re.compile(
    r"### \[(?:THUMBNAIL_PROMPT_TEXT|THUMBNAIL TEXT|PROMPT THUMBNAIL TEXT)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL | re.IGNORECASE,
)
THUMBNAIL_NOTEXT_SECTION_PATTERN = re.compile(
    r"### \[(?:THUMBNAIL_PROMPT_NOTEXT|THUMBNAIL NOTEXT|PROMPT THUMBNAIL NOTEXT)\]\n(.*?)(?=\n### \[|\Z)",
    flags=re.DOTALL | re.IGNORECASE,
)


def _normalize_metadata_label(value: str) -> str:
    normalized = unicodedata.normalize(
        "NFD",
        value.replace("Đ", "D").replace("đ", "d"),
    )
    without_accents = "".join(
        character
        for character in normalized
        if unicodedata.category(character) != "Mn"
    )
    return re.sub(r"[^A-Z0-9]+", " ", without_accents.upper()).strip()


def _clean_generated_title(value: str) -> str:
    cleaned = value.strip().strip("#*` ").strip('"“”')
    return re.sub(r"\s+", " ", cleaned).strip()


def _looks_like_outro_or_cta(val: str) -> bool:
    v = str(val or "").lower()
    markers = [
        "hẹn gặp lại quý vị",
        "hẹn gặp lại các bạn",
        "nhấn like",
        "đăng ký kênh",
        "bật chuông thông báo",
        "hội viên",
        "chia sẻ góc nhìn",
        "để lại ý kiến dưới phần bình luận",
    ]
    return len(str(val or "")) > 200 or any(m in v for m in markers)


def _is_likely_slug(val: str) -> bool:
    v = str(val or "").strip()
    if not v or len(v) > 100 or " " in v or "\n" in v:
        return False
    return bool(re.match(r"^[a-z0-9\-_]+$", v))


def _looks_like_thinking_or_meta(val: str) -> bool:
    v = str(val or "").strip()
    if not v:
        return True
    lower = v.lower()
    thinking_starters = (
        "calculat", "optimiz", "craft", "compos", "translat", "brainstorm",
        "clarif", "structur", "formulat", "outlin", "detail", "examin", "process",
        "reason", "expand", "fram", "connect", "organiz", "decid", "determin",
        "select", "plan", "construct", "build", "prepar", "address", "resolv",
        "revis", "adjust", "finaliz", "complet", "validat", "confirm", "consid",
        "weigh", "delv", "highlight", "focus", "extract", "synthesiz", "summariz",
        "generat", "creat", "verif", "check", "search", "analyz", "research",
        "look up", "refin", "draft", "explor", "review", "find", "gather",
        "evaluat", "investigat", "thought for", "worked for", "thinking", "stopped thinking",
        "đang suy nghĩ", "đã suy nghĩ", "đã dừng suy nghĩ",
    )
    if any(lower.startswith(starter) for starter in thinking_starters):
        return True
    if re.search(r"\b(?:title length|audio story|youtube title|ctr|seo keywords)\b", lower):
        return True
    return False


def extract_generated_video_title(generated_script: str) -> str:
    if not generated_script:
        return ""

    title_match = TITLE_SECTION_PATTERN.search(generated_script)
    if title_match:
        content = title_match.group(1).strip()
        lines = [l.strip() for l in content.splitlines() if l.strip()]
        for line in lines:
            line_clean = line.strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            if separator and _normalize_metadata_label(label) in GENERATED_TITLE_LABELS:
                title = _clean_generated_title(inline_value)
                if title and not _looks_like_outro_or_cta(title) and not _looks_like_thinking_or_meta(title):
                    return title
            cleaned = _clean_generated_title(line_clean)
            if cleaned and not _looks_like_outro_or_cta(cleaned) and not _looks_like_thinking_or_meta(cleaned):
                return cleaned

        # Fallback: if lines in TITLE section were long paragraphs, extract the first sentence
        for line in lines:
            line_clean = line.strip("#*` ")
            first_sentence = _clean_generated_title(re.split(r"[.!?\n]", line_clean)[0])
            if first_sentence and len(first_sentence) <= 100 and not _looks_like_outro_or_cta(first_sentence) and not _looks_like_thinking_or_meta(first_sentence):
                return first_sentence

    # Fallback: Check if SLUG section contains a title if title section was empty or outro
    slug_match = SLUG_SECTION_PATTERN.search(generated_script)
    if slug_match:
        slug_content = slug_match.group(1).strip()
        for line in slug_content.splitlines():
            line_clean = line.strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            candidate = inline_value if separator and _normalize_metadata_label(label) in {"SLUG", "URL SLUG"} else line_clean
            cleaned = _clean_generated_title(candidate)
            if cleaned and len(cleaned.split()) >= 3 and not _is_likely_slug(cleaned) and not _looks_like_outro_or_cta(cleaned):
                return cleaned

    metadata_match = METADATA_SECTION_PATTERN.search(generated_script)
    metadata = metadata_match.group(1) if metadata_match else generated_script
    lines = metadata.splitlines()

    for index, raw_line in enumerate(lines):
        line = raw_line.strip().strip("#*` ")
        label, separator, inline_value = line.partition(":")
        if _normalize_metadata_label(label) not in GENERATED_TITLE_LABELS:
            continue

        if separator:
            title = _clean_generated_title(inline_value)
            if title and not _looks_like_outro_or_cta(title) and not _looks_like_thinking_or_meta(title):
                return title

        for following_line in lines[index + 1:]:
            candidate = _clean_generated_title(following_line)
            if not candidate:
                continue
            if candidate.startswith("[") and candidate.endswith("]"):
                break
            candidate_label = candidate.partition(":")[0]
            if _normalize_metadata_label(candidate_label) in {
                "URL SLUG",
                "SLUG",
                "MO TA",
                "MO TA VIDEO",
                "DESCRIPTION",
                "HASHTAG",
                "HASHTAGS",
                "TAGS",
                "TAG",
                "THE TU KHOA",
                "BINH LUAN GHIM",
                "PINNED COMMENT",
                "QUIZ",
                "CHAPTERS",
                "PHAN DOAN",
                "THUMBNAIL",
            }:
                break
            if not _looks_like_outro_or_cta(candidate) and not _looks_like_thinking_or_meta(candidate):
                return candidate
    return ""


def extract_generated_video_description(generated_script: str) -> str:
    if not generated_script:
        return ""

    desc_match = DESCRIPTION_SECTION_PATTERN.search(generated_script)
    if desc_match:
        content = desc_match.group(1).strip()
        lines = [l.strip() for l in content.splitlines() if l.strip()]
        desc_lines = []
        for line in lines:
            line_clean = line.strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            if separator and _normalize_metadata_label(label) in GENERATED_DESCRIPTION_LABELS:
                if inline_value.strip():
                    desc_lines.append(inline_value.strip())
            else:
                desc_lines.append(line)
        result = "\n".join(desc_lines).strip()
        if result and not _is_likely_slug(result):
            return result


    metadata_match = METADATA_SECTION_PATTERN.search(generated_script)
    metadata = metadata_match.group(1) if metadata_match else generated_script
    lines = metadata.splitlines()

    for index, raw_line in enumerate(lines):
        line = raw_line.strip().strip("#*` ")
        label, separator, inline_value = line.partition(":")
        if _normalize_metadata_label(label) not in GENERATED_DESCRIPTION_LABELS:
            continue

        description_lines = []
        if separator and inline_value.strip():
            description_lines.append(inline_value.strip())

        for following_line in lines[index + 1:]:
            candidate = following_line.strip()
            if not candidate:
                continue
            if candidate.startswith("#"):
                break

            candidate_label, candidate_separator, _ = (
                candidate.strip("#*` ").partition(":")
            )
            normalized_label = _normalize_metadata_label(candidate_label)
            if candidate_separator and normalized_label in METADATA_FIELD_LABELS:
                break
            description_lines.append(candidate)

        return re.sub(r"\s+", " ", " ".join(description_lines)).strip()
    return ""


def extract_generated_video_hashtags(generated_script: str) -> str:
    if not generated_script:
        return ""
    hashtags_match = HASHTAGS_SECTION_PATTERN.search(generated_script)
    if hashtags_match:
        val = hashtags_match.group(1).strip()
        cleaned = re.sub(r"^[-*\s]*(?:hashtags?|thẻ\s+hashtag):\s*", "", val, flags=re.IGNORECASE).strip()
        hash_tokens = re.findall(r"(?<!\w)#[\w-]+", cleaned)
        if hash_tokens:
            return " ".join(hash_tokens[:10])
        if len(cleaned) <= 300 and not any(marker in cleaned for marker in ("[MC]:", "[KHACH_", "[HOST]:")):
            return cleaned
        return ""
    metadata_match = METADATA_SECTION_PATTERN.search(generated_script)
    if metadata_match:
        lines = metadata_match.group(1).splitlines()
        for line in lines:
            line_clean = line.strip().strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            if separator and _normalize_metadata_label(label) in {"HASHTAG", "HASHTAGS"}:
                inline_tokens = re.findall(r"(?<!\w)#[\w-]+", inline_value)
                return " ".join(inline_tokens[:10]) if inline_tokens else inline_value.strip()
            if "#" in line and not line.startswith("###") and not line.upper().startswith("TAGS:"):
                matches = re.findall(r"(?<!\w)#[\w-]+", line)
                if matches:
                    return " ".join(matches[:10])
    return ""


def extract_generated_video_tags(generated_script: str) -> str:
    if not generated_script:
        return ""
    tags_match = TAGS_SECTION_PATTERN.search(generated_script)
    if tags_match:
        val = tags_match.group(1).strip()
        return re.sub(r"^[-*\s]*(?:tags?|thẻ(?:\s+từ\s+khóa)?):\s*", "", val, flags=re.IGNORECASE).strip()
    metadata_match = METADATA_SECTION_PATTERN.search(generated_script)
    if metadata_match:
        lines = metadata_match.group(1).splitlines()
        for line in lines:
            line_clean = line.strip().strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            if separator and _normalize_metadata_label(label) in {"TAG", "TAGS", "THE TU KHOA", "THE"}:
                return inline_value.strip()
    return ""


def extract_generated_video_pinned_comment(generated_script: str) -> str:
    if not generated_script:
        return ""
    pinned_match = PINNED_COMMENT_SECTION_PATTERN.search(generated_script)
    if pinned_match:
        return pinned_match.group(1).strip()
    metadata_match = METADATA_SECTION_PATTERN.search(generated_script)
    if metadata_match:
        lines = metadata_match.group(1).splitlines()
        for idx, line in enumerate(lines):
            line_clean = line.strip().strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            if separator and _normalize_metadata_label(label) in {"BINH LUAN GHIM", "PINNED COMMENT"}:
                pinned_lines = [inline_value.strip()] if inline_value.strip() else []
                for follow in lines[idx + 1:]:
                    f_clean = follow.strip()
                    if not f_clean:
                        continue
                    if f_clean.partition(":")[1] and _normalize_metadata_label(f_clean.partition(":")[0]) in METADATA_FIELD_LABELS:
                        break
                    pinned_lines.append(f_clean)
                return "\n".join(pinned_lines).strip()
    return ""


def _is_likely_quiz_content(text: str) -> bool:
    if not text:
        return False
    t_lower = text.lower()
    has_choices = ("a." in t_lower or "a)" in t_lower or "a -" in t_lower) and (
        "b." in t_lower or "b)" in t_lower or "b -" in t_lower
    )
    has_answer = "đáp án" in t_lower or "câu trả lời" in t_lower or "answer" in t_lower
    return has_choices or has_answer


def extract_generated_video_quiz(generated_script: str) -> str:
    if not generated_script:
        return ""
    quiz_match = QUIZ_SECTION_PATTERN.search(generated_script)
    if quiz_match:
        content = quiz_match.group(1).strip()
        if _is_likely_quiz_content(content):
            return content

    # Self-healing fallback: Check if quiz was placed in CHAPTERS section
    ch_match = CHAPTERS_SECTION_PATTERN.search(generated_script)
    if ch_match:
        ch_content = ch_match.group(1).strip()
        if _is_likely_quiz_content(ch_content):
            return ch_content

    if quiz_match:
        content = quiz_match.group(1).strip()
        if content:
            return content

    metadata_match = METADATA_SECTION_PATTERN.search(generated_script)
    if metadata_match:
        lines = metadata_match.group(1).splitlines()
        for idx, line in enumerate(lines):
            line_clean = line.strip().strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            if separator and _normalize_metadata_label(label) in {"QUIZ", "CAU HOI", "CAU HOI KHAN GIA", "TRAC NGHIEM"}:
                quiz_lines = [inline_value.strip()] if inline_value.strip() else [line_clean]
                for follow in lines[idx + 1:]:
                    f_clean = follow.strip()
                    if not f_clean:
                        continue
                    if f_clean.partition(":")[1] and _normalize_metadata_label(f_clean.partition(":")[0]) in {"BINH LUAN GHIM", "CHAPTERS", "THUMBNAIL"}:
                        break
                    quiz_lines.append(f_clean)
                return "\n".join(quiz_lines).strip()
    return ""


def extract_generated_video_chapters(generated_script: str) -> str:
    if not generated_script:
        return ""
    ch_match = CHAPTERS_SECTION_PATTERN.search(generated_script)
    if ch_match:
        content = ch_match.group(1).strip()
        timestamp_lines = [
            line.strip()
            for line in content.splitlines()
            if re.match(r"^\s*(?:(?:\d{1,2}:)?\d{1,2}:\d{2})\s*(?:-|–|—)\s*\S+", line)
        ]
        if len(timestamp_lines) >= 3 and not (
            "đáp án" in content.lower() and ("a." in content.lower() or "b." in content.lower())
        ):
            return content

    # Self-healing fallback: Scan for timestamp markers in the whole script
    all_timestamp_lines = [
        line.strip()
        for line in generated_script.splitlines()
        if re.match(r"^\s*(?:(?:\d{1,2}:)?\d{1,2}:\d{2})\s*(?:-|–|—)\s*\S+", line)
    ]
    if len(all_timestamp_lines) >= 3:
        return "Nội dung chính trong video:\n\n" + "\n".join(all_timestamp_lines)

    return ""


def _slugify(text: str) -> str:
    normalized = unicodedata.normalize("NFD", text.replace("Đ", "D").replace("đ", "d"))
    without_accents = "".join(
        c for c in normalized if unicodedata.category(c) != "Mn"
    )
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", without_accents.lower()).strip("-")
    return re.sub(r"-+", "-", cleaned)


def extract_generated_video_slug(text: str, default_title: str = "") -> str:
    if not text:
        return _slugify(default_title) if default_title else ""

    slug_match = SLUG_SECTION_PATTERN.search(text)
    if slug_match:
        val = slug_match.group(1).strip()
        lines = [l.strip() for l in val.splitlines() if l.strip()]
        for line in lines:
            line_clean = line.strip("#*` ")
            label, separator, inline_value = line_clean.partition(":")
            if separator and _normalize_metadata_label(label) in {"SLUG", "URL SLUG"}:
                val_clean = inline_value.strip().strip('"“”\'` ')
                while ":" in val_clean:
                    val_clean = val_clean.partition(":")[2].strip().strip('"“”\'` ')
                s = _slugify(val_clean)
                if s:
                    return s
            s = _slugify(line_clean)
            if s:
                return s

    metadata_match = METADATA_SECTION_PATTERN.search(text)
    section = metadata_match.group(1) if metadata_match else text
    lines = section.splitlines()
    for raw_line in lines:
        line = raw_line.strip().strip("#*` ")
        label, separator, inline_value = line.partition(":")
        norm_label = _normalize_metadata_label(label)
        if norm_label in {"SLUG", "URL SLUG"}:
            val = inline_value.strip().strip('"“”\'` ')
            while ":" in val:
                val = val.partition(":")[2].strip().strip('"“”\'` ')
            slug = _slugify(val)
            if slug:
                return slug
    title = extract_generated_video_title(text) or default_title
    if not title:
        title = text.strip()
    return _slugify(title)


def resolve_render_filename(
    video_id: int,
    base_slug: str,
    renders_dir: Path | str | None = None,
) -> str:
    target_dir = Path(renders_dir) if renders_dir else Path("renders")
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        own_artifact = conn.execute(
            "SELECT path FROM video_artifacts WHERE video_id = ? AND artifact_type = 'final_mp4' ORDER BY id DESC LIMIT 1",
            (video_id,),
        ).fetchone()
        if own_artifact:
            own_stem = Path(own_artifact["path"]).stem
            if own_stem == base_slug or own_stem.startswith(f"{base_slug}-"):
                return own_stem

        other_artifacts = conn.execute(
            "SELECT video_id, path FROM video_artifacts WHERE video_id != ? AND artifact_type = 'final_mp4'",
            (video_id,),
        ).fetchall()
        used_stems = {Path(row["path"]).stem for row in other_artifacts}

        candidate = base_slug
        candidate_file = target_dir / f"{candidate}.mp4"
        if candidate not in used_stems and not candidate_file.exists():
            return candidate

        index = 1
        while True:
            candidate = f"{base_slug}-{index}"
            candidate_file = target_dir / f"{candidate}.mp4"
            if candidate not in used_stems and not candidate_file.exists():
                return candidate
            index += 1
    finally:
        conn.close()


def normalize_search_text(value: str) -> str:
    normalized = unicodedata.normalize(
        "NFD",
        (value or "").replace("Đ", "D").replace("đ", "d"),
    )
    without_accents = "".join(
        character
        for character in normalized
        if unicodedata.category(character) != "Mn"
    )
    searchable = re.sub(r"[^a-z0-9]+", " ", without_accents.casefold())
    return re.sub(r"\s+", " ", searchable).strip()


def build_video_search_text(
    original_url: str,
    original_title: str,
    generated_script: str,
    generated_title: str = "",
) -> str:
    resolved_generated_title = (
        generated_title or extract_generated_video_title(generated_script)
    )
    generated_description = extract_generated_video_description(generated_script)
    return normalize_search_text(
        " ".join(
            part
            for part in (
                original_url,
                original_title,
                resolved_generated_title,
                generated_description,
            )
            if part
        )
    )



VIDEO_PRODUCTION_BACKUP_SUFFIX = ".pre_video_production_v1.bak"

def _backup_database_before_video_production() -> None:
    """Create one consistent backup before adding production workflow tables."""
    if not DB_PATH.exists():
        return
    backup_path = DB_PATH.with_name(DB_PATH.name + VIDEO_PRODUCTION_BACKUP_SUFFIX)
    if backup_path.exists():
        return
    source = sqlite3.connect(str(DB_PATH), timeout=30.0)
    try:
        existing = source.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'video_artifacts'"
        ).fetchone()
        if existing:
            return
        destination = sqlite3.connect(str(backup_path), timeout=30.0)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()

def _remove_orphan_video_dependencies(connection: sqlite3.Connection) -> dict:
    removed = {}
    for table in (
        "system_jobs",
        "audio_tasks",
        "audio_reviews",
        "video_publications",
    ):
        cursor = connection.execute(
            f"DELETE FROM {table} "
            "WHERE video_id IS NOT NULL "
            "AND NOT EXISTS ("
            f"SELECT 1 FROM videos WHERE videos.id = {table}.video_id"
            ")"
        )
        removed[table] = cursor.rowcount
    return removed


def remove_orphan_video_dependencies() -> dict:
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        removed = _remove_orphan_video_dependencies(conn)
        conn.execute("COMMIT")
        return removed
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

def _backup_database_before_tts_v2() -> None:
    """Create one consistent backup immediately before the TTS v2 migration."""
    if not DB_PATH.exists():
        return
    source = sqlite3.connect(str(DB_PATH))
    try:
        existing_tables = {
            row[0]
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        required_columns = {
            "videos": "tts_provider_id",
            "audio_tasks": "tts_provider_id",
            "system_jobs": "tts_provider_id",
        }
        needs_migration = any(
            table in existing_tables
            and column
            not in {
                row[1]
                for row in source.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for table, column in required_columns.items()
        )
        if not needs_migration:
            return
        backup_path = DB_PATH.with_name(f"{DB_PATH.name}{TTS_V2_BACKUP_SUFFIX}")
        if backup_path.exists():
            return
        backup = sqlite3.connect(str(backup_path))
        try:
            source.backup(backup)
        finally:
            backup.close()
    finally:
        source.close()


def _publication_channel_requires_migration(conn: sqlite3.Connection) -> bool:
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("video_publications",),
    ).fetchone()
    if table_exists is None:
        return False
    channel_column = next(
        (
            row
            for row in conn.execute(
                "PRAGMA table_info(video_publications)"
            ).fetchall()
            if row[1] == "youtube_channel_id"
        ),
        None,
    )
    return channel_column is not None and bool(channel_column[3])


def _backup_database_before_nullable_publication_channel() -> None:
    """Create one consistent backup immediately before rebuilding publications."""
    if not DB_PATH.exists():
        return
    source = sqlite3.connect(str(DB_PATH))
    try:
        if not _publication_channel_requires_migration(source):
            return
        backup_path = DB_PATH.with_name(
            f"{DB_PATH.name}{NULLABLE_PUBLICATION_CHANNEL_BACKUP_SUFFIX}"
        )
        if backup_path.exists():
            return
        backup = sqlite3.connect(str(backup_path))
        try:
            source.backup(backup)
        finally:
            backup.close()
    finally:
        source.close()


def _migrate_nullable_publication_channel() -> None:
    """Allow unverified publications while preserving IDs and child records."""
    if not DB_PATH.exists():
        return
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    try:
        if not _publication_channel_requires_migration(conn):
            return
        foreign_keys_enabled = bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        if foreign_keys_enabled:
            conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS video_publications_nullable_migration")
        conn.execute(
            '''
            CREATE TABLE video_publications_nullable_migration (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id INTEGER NOT NULL,
                youtube_channel_id INTEGER,
                youtube_video_id TEXT NOT NULL UNIQUE,
                published_url TEXT NOT NULL,
                published_title TEXT DEFAULT '',
                published_at TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE,
                FOREIGN KEY(youtube_channel_id) REFERENCES youtube_channels(id) ON DELETE CASCADE
            )
            '''
        )
        conn.execute(
            '''
            INSERT INTO video_publications_nullable_migration (
                id, video_id, youtube_channel_id, youtube_video_id,
                published_url, published_title, published_at,
                created_at, updated_at
            )
            SELECT id, video_id, youtube_channel_id, youtube_video_id,
                   published_url, published_title, published_at,
                   created_at, updated_at
            FROM video_publications
            '''
        )
        conn.execute("DROP TABLE video_publications")
        conn.execute(
            "ALTER TABLE video_publications_nullable_migration "
            "RENAME TO video_publications"
        )
        conn.execute(
            "CREATE INDEX idx_video_publications_video "
            "ON video_publications(video_id)"
        )
        conn.execute(
            "CREATE INDEX idx_video_publications_channel "
            "ON video_publications(youtube_channel_id)"
        )
        conn.execute("COMMIT")
        if foreign_keys_enabled:
            conn.execute("PRAGMA foreign_keys = ON")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _backup_database_before_tts_v2()
    _backup_database_before_nullable_publication_channel()
    _migrate_nullable_publication_channel()
    _backup_database_before_video_production()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            title TEXT NOT NULL,
            transcript TEXT NOT NULL,
            generated_script TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_published INTEGER DEFAULT 0,
            chat_url TEXT DEFAULT '',
            prompt_version TEXT DEFAULT '',
            generated_title TEXT DEFAULT '',
            search_text TEXT DEFAULT '',
            voice_id TEXT DEFAULT '',
            voice_name TEXT DEFAULT '',
            tts_provider_id TEXT DEFAULT 'genmax',
            voice_revision INTEGER DEFAULT 1,
            voice_snapshot_json TEXT DEFAULT '{}',
            audio_duration_seconds REAL,
            video_status TEXT NOT NULL DEFAULT 'active',
            source_type TEXT NOT NULL DEFAULT 'generated',
            description TEXT DEFAULT ''
        )
    ''')
    # Try adding the column if upgrading from older version
    try:
        c.execute("ALTER TABLE videos ADD COLUMN is_published INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN chat_url TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN prompt_version TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN generated_title TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN search_text TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN voice_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN voice_name TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN audio_duration_seconds REAL")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute(
            "ALTER TABLE videos ADD COLUMN video_status "
            "TEXT NOT NULL DEFAULT 'active'"
        )
    except sqlite3.OperationalError:
        pass
    try:
        c.execute(
            "ALTER TABLE videos ADD COLUMN source_type "
            "TEXT NOT NULL DEFAULT 'generated'"
        )
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE videos ADD COLUMN description TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    c.execute(
        "UPDATE videos SET video_status = ? "
        "WHERE video_status IS NULL OR video_status NOT IN (?, ?)",
        (VIDEO_STATUS_ACTIVE, VIDEO_STATUS_ACTIVE, VIDEO_STATUS_ERROR),
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(video_status)"
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_source_type ON videos(source_type)"
    )
    c.execute('''
        CREATE TABLE IF NOT EXISTS audio_tasks (
            video_id INTEGER PRIMARY KEY,
            request_hash TEXT NOT NULL,
            task_id TEXT NOT NULL,
            status TEXT NOT NULL,
            audio_url TEXT DEFAULT '',
            error TEXT DEFAULT '',
            segments_json TEXT DEFAULT '',
            voice_id TEXT DEFAULT '',
            voice_name TEXT DEFAULT '',
            tts_provider_id TEXT DEFAULT 'genmax',
            voice_revision INTEGER DEFAULT 1,
            voice_snapshot_json TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE
        )
    ''')
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_audio_tasks_request_hash '
        'ON audio_tasks(request_hash)'
    )
    c.execute('''
        CREATE TABLE IF NOT EXISTS audio_reviews (
            video_id INTEGER PRIMARY KEY,
            script_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            report_json TEXT DEFAULT '{}',
            reviewed_at TEXT DEFAULT '',
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS script_body_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            job_id TEXT NOT NULL DEFAULT '',
            base_script_hash TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'body',
            original_body TEXT NOT NULL,
            original_narration TEXT NOT NULL DEFAULT '',
            candidate_body TEXT NOT NULL DEFAULT '',
            candidate_body_hash TEXT NOT NULL DEFAULT '',
            candidate_narration TEXT NOT NULL DEFAULT '',
            candidate_narration_hash TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'queued',
            report_json TEXT NOT NULL DEFAULT '{}',
            chat_url TEXT NOT NULL DEFAULT '',
            prompt_version TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE
        )
    ''')
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_script_body_revisions_video '
        'ON script_body_revisions(video_id, created_at DESC)'
    )
    for column_definition in (
        "scope TEXT NOT NULL DEFAULT 'body'",
        "original_narration TEXT NOT NULL DEFAULT ''",
        "candidate_narration TEXT NOT NULL DEFAULT ''",
        "candidate_narration_hash TEXT NOT NULL DEFAULT ''",
    ):
        try:
            c.execute(
                f"ALTER TABLE script_body_revisions ADD COLUMN {column_definition}"
            )
        except sqlite3.OperationalError:
            pass
    c.execute('''
        CREATE TABLE IF NOT EXISTS metadata_reviews (
            video_id INTEGER PRIMARY KEY,
            script_hash TEXT NOT NULL,
            metadata_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            report_json TEXT DEFAULT '{}',
            reviewed_at TEXT DEFAULT '',
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS tts_previews (
            id TEXT PRIMARY KEY,
            provider_task_id TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            text TEXT NOT NULL,
            character_count INTEGER NOT NULL,
            voice_id TEXT NOT NULL,
            voice_name TEXT NOT NULL,
            tts_provider_id TEXT NOT NULL,
            voice_revision INTEGER NOT NULL DEFAULT 1,
            voice_snapshot_json TEXT NOT NULL DEFAULT '{}',
            audio_filename TEXT DEFAULT '',
            duration_seconds REAL,
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    ''')
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_tts_previews_expiry '
        'ON tts_previews(expires_at)'
    )
    c.execute('''
        CREATE TABLE IF NOT EXISTS system_jobs (
            id TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL,
            title TEXT DEFAULT '',
            progress TEXT DEFAULT '',
            payload_json TEXT DEFAULT '{}',
            result_json TEXT DEFAULT '{}',
            error TEXT DEFAULT '',
            video_id INTEGER,
            prompt_version TEXT DEFAULT '',
            voice_id TEXT DEFAULT '',
            voice_name TEXT DEFAULT '',
            tts_provider_id TEXT DEFAULT 'genmax',
            voice_revision INTEGER DEFAULT 1,
            voice_snapshot_json TEXT DEFAULT '{}',
            attempt INTEGER DEFAULT 0,
            recovery_count INTEGER DEFAULT 0,
            resume_from_step TEXT DEFAULT '',
            next_retry_at TEXT DEFAULT '',
            cancel_requested INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT DEFAULT '',
            finished_at TEXT DEFAULT '',
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE SET NULL
        )
    ''')
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_system_jobs_queue '
        'ON system_jobs(job_type, status, created_at)'
    )
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_system_jobs_status_created '
        'ON system_jobs(status, created_at DESC)'
    )
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_system_jobs_created '
        'ON system_jobs(created_at DESC)'
    )
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_system_jobs_video_id '
        'ON system_jobs(video_id)'
    )
    c.execute('''
        CREATE TABLE IF NOT EXISTS short_video_items (
            id TEXT PRIMARY KEY,
            project_key TEXT NOT NULL,
            profile_version TEXT NOT NULL,
            title TEXT NOT NULL,
            source_text TEXT NOT NULL,
            status TEXT NOT NULL,
            current_stage TEXT DEFAULT '',
            job_id TEXT DEFAULT '',
            manifest_json TEXT NOT NULL DEFAULT '{}',
            options_json TEXT NOT NULL DEFAULT '{}',
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            reviewed_at TEXT DEFAULT '',
            completed_at TEXT DEFAULT ''
        )
    ''')
    try:
        c.execute(
            "ALTER TABLE short_video_items "
            "ADD COLUMN options_json TEXT NOT NULL DEFAULT '{}'"
        )
    except sqlite3.OperationalError:
        pass
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_short_video_items_project_status '
        'ON short_video_items(project_key, status, created_at DESC)'
    )
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_short_video_items_job '
        'ON short_video_items(job_id)'
    )
    c.execute('''
        CREATE TABLE IF NOT EXISTS short_video_audio_previews (
            id TEXT PRIMARY KEY,
            project_key TEXT NOT NULL,
            profile_id TEXT NOT NULL,
            request_hash TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            poem_excerpt TEXT NOT NULL,
            job_id TEXT NOT NULL,
            audio_filename TEXT DEFAULT '',
            duration_seconds REAL,
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    ''')
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_short_video_audio_previews_expiry '
        'ON short_video_audio_previews(expires_at)'
    )
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_short_video_audio_previews_job '
        'ON short_video_audio_previews(job_id)'
    )
    c.execute('''
        CREATE TABLE IF NOT EXISTS youtube_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            thumbnail_url TEXT DEFAULT '',
            access_token_encrypted TEXT DEFAULT '',
            refresh_token_encrypted TEXT DEFAULT '',
            token_expiry TEXT DEFAULT '',
            scope TEXT DEFAULT '',
            oauth_client_id TEXT DEFAULT '',
            status TEXT DEFAULT 'connected',
            reply_instruction TEXT DEFAULT '',
            auto_mode TEXT DEFAULT 'draft_only',
            daily_reply_limit INTEGER DEFAULT 50,
            reply_interval_minutes INTEGER DEFAULT 5,
            quarter_hour_reply_limit INTEGER DEFAULT 3,
            hourly_reply_limit INTEGER DEFAULT 10,
            video_half_hour_reply_limit INTEGER DEFAULT 3,
            backlog_daily_reply_limit INTEGER DEFAULT 20,
            reply_window_start TEXT DEFAULT '08:00',
            reply_window_end TEXT DEFAULT '22:00',
            reply_paused INTEGER DEFAULT 0,
            auto_sync INTEGER DEFAULT 1,
            sync_interval_minutes INTEGER DEFAULT 10,
            last_sync_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS video_publications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            youtube_channel_id INTEGER,
            youtube_video_id TEXT NOT NULL UNIQUE,
            published_url TEXT NOT NULL,
            published_title TEXT DEFAULT '',
            published_at TEXT DEFAULT '',
            pinned_comment_status TEXT NOT NULL DEFAULT '',
            pinned_comment_id TEXT DEFAULT '',
            pinned_comment_posted_at TEXT DEFAULT '',
            pinned_comment_pinned_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE,
            FOREIGN KEY(youtube_channel_id) REFERENCES youtube_channels(id) ON DELETE CASCADE
        )
    ''')
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_video_publications_video '
        'ON video_publications(video_id)'
    )
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_video_publications_channel '
        'ON video_publications(youtube_channel_id)'
    )
    c.execute('''
        CREATE TABLE IF NOT EXISTS youtube_comments (
            comment_id TEXT PRIMARY KEY,
            thread_id TEXT DEFAULT '',
            publication_id INTEGER NOT NULL,
            parent_id TEXT DEFAULT '',
            author_name TEXT DEFAULT '',
            author_channel_id TEXT DEFAULT '',
            author_avatar_url TEXT DEFAULT '',
            text TEXT NOT NULL,
            like_count INTEGER DEFAULT 0,
            published_at TEXT DEFAULT '',
            source_updated_at TEXT DEFAULT '',
            can_reply INTEGER DEFAULT 1,
            total_reply_count INTEGER DEFAULT 0,
            risk_level TEXT DEFAULT 'low',
            risk_reason TEXT DEFAULT '',
            status TEXT DEFAULT 'new',
            draft_reply TEXT DEFAULT '',
            reply_youtube_id TEXT DEFAULT '',
            reply_text TEXT DEFAULT '',
            reply_published_at TEXT DEFAULT '',
            auto_reply_priority INTEGER DEFAULT 0,
            auto_reply_reason TEXT DEFAULT '',
            is_hearted INTEGER DEFAULT 0,
            error TEXT DEFAULT '',
            synced_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(publication_id) REFERENCES video_publications(id) ON DELETE CASCADE
        )
    ''')
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_youtube_comments_status '
        'ON youtube_comments(status, published_at)'
    )
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_youtube_comments_publication '
        'ON youtube_comments(publication_id)'
    )
    for column_definition in (
        "auto_sync INTEGER DEFAULT 1",
        "sync_interval_minutes INTEGER DEFAULT 10",
        "reply_interval_minutes INTEGER DEFAULT 5",
        "quarter_hour_reply_limit INTEGER DEFAULT 3",
        "hourly_reply_limit INTEGER DEFAULT 10",
        "video_half_hour_reply_limit INTEGER DEFAULT 3",
        "backlog_daily_reply_limit INTEGER DEFAULT 20",
        "reply_window_start TEXT DEFAULT '08:00'",
        "reply_window_end TEXT DEFAULT '22:00'",
        "reply_paused INTEGER DEFAULT 0",
        "oauth_client_id TEXT DEFAULT ''",
    ):
        try:
            c.execute(f"ALTER TABLE youtube_channels ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass
    for column_definition in (
        "risk_level TEXT DEFAULT 'low'",
        "risk_reason TEXT DEFAULT ''",
        "reply_published_at TEXT DEFAULT ''",
        "auto_reply_priority INTEGER DEFAULT 0",
        "auto_reply_reason TEXT DEFAULT ''",
        "is_hearted INTEGER DEFAULT 0",
    ):
        try:
            c.execute(f"ALTER TABLE youtube_comments ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass
    try:
        c.execute("ALTER TABLE audio_tasks ADD COLUMN segments_json TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE audio_tasks ADD COLUMN voice_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE audio_tasks ADD COLUMN voice_name TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    for table_name in ("videos", "audio_tasks", "system_jobs"):
        for column_definition in (
            "tts_provider_id TEXT DEFAULT 'genmax'",
            "voice_revision INTEGER DEFAULT 1",
            "voice_snapshot_json TEXT DEFAULT '{}'",
        ):
            try:
                c.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN {column_definition}"
                )
            except sqlite3.OperationalError:
                pass
    try:
        c.execute("ALTER TABLE system_jobs ADD COLUMN voice_name TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    c.execute(
        "UPDATE videos SET tts_provider_id = 'genmax' "
        "WHERE COALESCE(tts_provider_id, '') = ''"
    )
    c.execute(
        "UPDATE audio_tasks SET tts_provider_id = 'genmax' "
        "WHERE COALESCE(tts_provider_id, '') = ''"
    )
    c.execute(
        "UPDATE system_jobs SET tts_provider_id = 'genmax' "
        "WHERE COALESCE(tts_provider_id, '') = ''"
    )
    for table_name in ("videos", "audio_tasks", "system_jobs"):
        rows = c.execute(
            f"SELECT rowid, voice_id, voice_name, tts_provider_id, voice_revision "
            f"FROM {table_name} WHERE COALESCE(voice_id, '') != '' "
            "AND COALESCE(voice_snapshot_json, '') IN ('', '{}')"
        ).fetchall()
        snapshots = [
            (
                json.dumps(
                    {
                        "voice_id": voice_id,
                        "voice_name": voice_name or "",
                        "provider_id": provider_id or "genmax",
                        "provider_voice_id": voice_id,
                        "voice_revision": int(revision or 1),
                        "config": {},
                    },
                    ensure_ascii=False,
                ),
                row_id,
            )
            for row_id, voice_id, voice_name, provider_id, revision in rows
        ]
        c.executemany(
            f"UPDATE {table_name} SET voice_snapshot_json = ? WHERE rowid = ?",
            snapshots,
        )
    for column_definition in (
        "recovery_count INTEGER DEFAULT 0",
        "resume_from_step TEXT DEFAULT ''",
        "next_retry_at TEXT DEFAULT ''",
    ):
        try:
            c.execute(f"ALTER TABLE system_jobs ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass
    c.execute(
        "SELECT id, generated_script FROM videos "
        "WHERE COALESCE(generated_title, '') = ''"
    )
    generated_title_updates = [
        (extract_generated_video_title(script), video_id)
        for video_id, script in c.fetchall()
    ]
    c.executemany(
        "UPDATE videos SET generated_title = ? WHERE id = ?",
        [update for update in generated_title_updates if update[0]],
    )
    c.execute(
        "SELECT id, url, title, generated_script, generated_title FROM videos"
    )
    search_text_updates = [
        (
            build_video_search_text(url, title, script, generated_title),
            video_id,
        )
        for video_id, url, title, script, generated_title in c.fetchall()
    ]
    c.executemany(
        "UPDATE videos SET search_text = ? WHERE id = ?",
        search_text_updates,
    )
    c.execute("""
        CREATE TABLE IF NOT EXISTS fb_crossposter_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_channel_id TEXT DEFAULT '',
            source_channel_title TEXT DEFAULT '',
            source_gpm_profile_id TEXT DEFAULT '',
            source_download_mode TEXT NOT NULL DEFAULT 'youtube_public',
            target_fb_page_id TEXT DEFAULT '',
            target_fb_page_name TEXT DEFAULT '',
            target_gpm_profile_id TEXT DEFAULT '',
            target_access_token TEXT DEFAULT '',
            target_access_token_encrypted TEXT DEFAULT '',
            daily_quota INTEGER DEFAULT 2,
            schedule_times_json TEXT DEFAULT '["11:30", "19:30"]',
            lead_time_minutes INTEGER DEFAULT 60,
            post_template TEXT DEFAULT '',
            sort_order_mode TEXT DEFAULT 'oldest_first',
            auto_sync_enabled INTEGER DEFAULT 0,
            auto_sync_type TEXT DEFAULT 'interval',
            auto_sync_interval_hours INTEGER DEFAULT 6,
            auto_sync_fixed_times_json TEXT DEFAULT '["06:00", "18:00"]',
            last_synced_at TEXT DEFAULT '',
            auto_publish_enabled INTEGER DEFAULT 0,
            convert_to_vertical INTEGER DEFAULT 0,
            default_tags_json TEXT DEFAULT '[]',
            upload_mode TEXT DEFAULT 'browser',
            publication_timezone TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT ''
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS fb_crossposter_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_page_id TEXT DEFAULT '',
            youtube_id TEXT NOT NULL,
            youtube_url TEXT NOT NULL,
            original_title TEXT NOT NULL,
            original_description TEXT DEFAULT '',
            original_tags_json TEXT DEFAULT '[]',
            thumbnail_url TEXT DEFAULT '',
            youtube_upload_date TEXT DEFAULT '',
            fb_title TEXT DEFAULT '',
            fb_description TEXT DEFAULT '',
            fb_description_source TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            scheduled_publish_time INTEGER DEFAULT 0,
            fb_post_id TEXT DEFAULT '',
            error_message TEXT DEFAULT '',
            sort_order INTEGER DEFAULT 0,
            file_size_bytes INTEGER DEFAULT 0,
            meta_published INTEGER,
            meta_video_status TEXT DEFAULT '',
            meta_scheduled_publish_time INTEGER DEFAULT 0,
            meta_status_json TEXT DEFAULT '{}',
            meta_verified_at TEXT DEFAULT '',
            meta_state TEXT DEFAULT '',
            meta_state_since TEXT DEFAULT '',
            meta_error_message TEXT DEFAULT '',
            upload_session_id TEXT DEFAULT '',
            upload_video_id TEXT DEFAULT '',
            upload_phase TEXT DEFAULT '',
            upload_retry_count INTEGER DEFAULT 0,
            upload_next_retry_at TEXT DEFAULT '',
            previous_fb_post_id TEXT DEFAULT '',
            cleanup_status TEXT DEFAULT '',
            repair_history_json TEXT DEFAULT '[]',
            checkpoint_phase TEXT DEFAULT '',
            checkpoint_data_json TEXT DEFAULT '{}',
            checkpoint_screenshot TEXT DEFAULT '',
            can_resume INTEGER DEFAULT 0,
            active_job_id TEXT DEFAULT '',
            claimed_at TEXT DEFAULT '',
            last_error_id TEXT DEFAULT '',
            error_code TEXT DEFAULT '',
            error_retryable INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            UNIQUE(youtube_id, target_page_id)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_fb_crossposter_queue_status ON fb_crossposter_queue(status)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_fb_crossposter_queue_sort ON fb_crossposter_queue(sort_order)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_fb_queue_page_status ON fb_crossposter_queue(target_page_id, status, scheduled_publish_time)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS fb_meta_calendar_occupancy (
            target_page_id TEXT NOT NULL,
            scheduled_publish_time INTEGER NOT NULL,
            title TEXT DEFAULT '',
            source TEXT NOT NULL DEFAULT 'meta_calendar',
            synced_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (target_page_id, scheduled_publish_time)
        )
    """)
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_fb_meta_calendar_page_time "
        "ON fb_meta_calendar_occupancy(target_page_id, scheduled_publish_time)"
    )

    try:
        c.execute(
            "ALTER TABLE fb_crossposter_settings "
            "ADD COLUMN target_access_token_encrypted TEXT DEFAULT ''"
        )
    except sqlite3.OperationalError:
        pass
    for column_definition in (
        # SQLite rejects CURRENT_TIMESTAMP as an ALTER TABLE default. Existing
        # rows receive an empty legacy value; new writes provide an explicit timestamp.
        "created_at TEXT DEFAULT ''",
        "convert_to_vertical INTEGER DEFAULT 0",
        "default_tags_json TEXT DEFAULT '[]'",
        "upload_mode TEXT DEFAULT 'browser'",
        "source_download_mode TEXT NOT NULL DEFAULT 'youtube_public'",
        "publication_timezone TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh'",
    ):
        try:
            c.execute(
                f"ALTER TABLE fb_crossposter_settings ADD COLUMN {column_definition}"
            )
        except sqlite3.OperationalError:
            pass

    for column_definition in (
        "checkpoint_phase TEXT DEFAULT ''",
        "checkpoint_data_json TEXT DEFAULT '{}'",
        "checkpoint_screenshot TEXT DEFAULT ''",
        "can_resume INTEGER DEFAULT 0",
        "active_job_id TEXT DEFAULT ''",
        "claimed_at TEXT DEFAULT ''",
        "last_error_id TEXT DEFAULT ''",
        "error_code TEXT DEFAULT ''",
        "error_retryable INTEGER DEFAULT 0",
    ):
        try:
            c.execute(
                f"ALTER TABLE fb_crossposter_queue ADD COLUMN {column_definition}"
            )
        except sqlite3.OperationalError:
            pass
    _migrate_fb_crossposter_token_storage(conn)

    # Video Production columns
    for column_definition in (
        "production_snapshot_json TEXT NOT NULL DEFAULT '{}'",
        "render_status TEXT NOT NULL DEFAULT ''",
        "publish_status TEXT NOT NULL DEFAULT ''",
        "current_stage TEXT NOT NULL DEFAULT ''",
        "production_progress TEXT NOT NULL DEFAULT ''",
        "blocking_reason TEXT NOT NULL DEFAULT ''",
        "flow_project_url TEXT DEFAULT ''",
        "flow_scene_count INTEGER DEFAULT 0",
        "flow_completed_scenes INTEGER DEFAULT 0",
    ):
        try:
            c.execute(f"ALTER TABLE videos ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass

    # YouTube Channel publication columns
    for column_definition in (
        "publication_timezone TEXT DEFAULT 'Asia/Ho_Chi_Minh'",
        "publication_slots_json TEXT DEFAULT '[]'",
        "publication_daily_limit INTEGER DEFAULT 1",
        "publication_lead_minutes INTEGER DEFAULT 120",
        "publication_paused INTEGER DEFAULT 0",
        "public_upload_verified INTEGER DEFAULT 0",
        "gpm_profile_id TEXT DEFAULT ''",
        "gpm_profile_name TEXT DEFAULT ''",
        "gpm_proxy_info TEXT DEFAULT ''",
        "gpm_proxy_info_encrypted TEXT DEFAULT ''",
        "interaction_mode TEXT DEFAULT 'gpm_browser'",
        "auto_heart INTEGER DEFAULT 1",
    ):
        try:
            c.execute(f"ALTER TABLE youtube_channels ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass
    _migrate_youtube_channel_proxy_storage(conn)

    # Video publication columns
    for column_definition in (
        "privacy_status TEXT NOT NULL DEFAULT 'public'",
        "processing_status TEXT NOT NULL DEFAULT 'succeeded'",
        "scheduled_at TEXT DEFAULT ''",
        "artifact_hash TEXT DEFAULT ''",
        "pinned_comment_status TEXT NOT NULL DEFAULT ''",
        "pinned_comment_id TEXT DEFAULT ''",
        "pinned_comment_posted_at TEXT DEFAULT ''",
        "pinned_comment_pinned_at TEXT DEFAULT ''",
    ):
        try:
            c.execute(f"ALTER TABLE video_publications ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass

    # New tables
    c.execute("""
        CREATE TABLE IF NOT EXISTS video_artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            artifact_type TEXT NOT NULL,
            path TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            mime_type TEXT DEFAULT '',
            size_bytes INTEGER NOT NULL DEFAULT 0,
            duration_seconds REAL,
            width INTEGER,
            height INTEGER,
            codecs_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE,
            UNIQUE(video_id, artifact_type, content_hash)
        )
    """)
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_video_artifacts_video_type '
        'ON video_artifacts(video_id, artifact_type, status)'
    )

    c.execute("""
        CREATE TABLE IF NOT EXISTS flow_projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL UNIQUE,
            project_id TEXT NOT NULL,
            project_url TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (video_id) REFERENCES videos (id) ON DELETE CASCADE
        )
    """)
    try:
        c.execute(
            "ALTER TABLE flow_projects ADD COLUMN reset_requested INTEGER NOT NULL DEFAULT 0"
        )
    except sqlite3.OperationalError:
        pass

    c.execute("""
        CREATE TABLE IF NOT EXISTS youtube_publish_workflows (
            id TEXT PRIMARY KEY,
            video_id INTEGER NOT NULL,
            youtube_channel_id INTEGER NOT NULL,
            artifact_id INTEGER NOT NULL,
            system_job_id TEXT DEFAULT '',
            status TEXT NOT NULL,
            stage TEXT NOT NULL,
            snapshot_json TEXT NOT NULL DEFAULT '{}',
            upload_session_encrypted TEXT DEFAULT '',
            upload_offset INTEGER NOT NULL DEFAULT 0,
            youtube_video_id TEXT DEFAULT '',
            publication_id INTEGER,
            caption_id TEXT DEFAULT '',
            scheduled_at TEXT DEFAULT '',
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE,
            FOREIGN KEY(youtube_channel_id) REFERENCES youtube_channels(id) ON DELETE RESTRICT,
            FOREIGN KEY(artifact_id) REFERENCES video_artifacts(id) ON DELETE RESTRICT,
            FOREIGN KEY(publication_id) REFERENCES video_publications(id) ON DELETE SET NULL
        )
    """)
    try:
        c.execute("ALTER TABLE youtube_publish_workflows ADD COLUMN caption_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_publish_workflows_video_channel '
        'ON youtube_publish_workflows(video_id, youtube_channel_id, status)'
    )

    c.execute("""
        CREATE TABLE IF NOT EXISTS competitor_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT NOT NULL UNIQUE,
            canonical_url TEXT NOT NULL,
            handle TEXT DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            thumbnail_url TEXT DEFAULT '',
            last_resolved_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS competitor_watch_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            competitor_channel_id INTEGER NOT NULL,
            prompt_version TEXT NOT NULL,
            target_youtube_channel_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'paused',
            publication_mode TEXT NOT NULL DEFAULT 'inherit',
            window_mode TEXT NOT NULL DEFAULT 'learned',
            guest_voice_pool TEXT NOT NULL DEFAULT '',
            manual_windows_json TEXT NOT NULL DEFAULT '[]',
            baseline_complete INTEGER NOT NULL DEFAULT 0,
            baseline_video_count INTEGER NOT NULL DEFAULT 0,
            last_scan_at TEXT DEFAULT '',
            last_success_at TEXT DEFAULT '',
            next_scan_at TEXT DEFAULT '',
            error_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT DEFAULT '',
            scan_strategy TEXT NOT NULL DEFAULT 'auto',
            last_scan_source TEXT DEFAULT '',
            rss_failure_count INTEGER NOT NULL DEFAULT 0,
            rss_retry_after TEXT DEFAULT '',
            fallback_failure_count INTEGER NOT NULL DEFAULT 0,
            last_fallback_at TEXT DEFAULT '',
            content_format TEXT NOT NULL DEFAULT 'long',
            dispatch_mode TEXT NOT NULL DEFAULT 'production',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(competitor_channel_id) REFERENCES competitor_channels(id) ON DELETE CASCADE,
            FOREIGN KEY(target_youtube_channel_id) REFERENCES youtube_channels(id) ON DELETE RESTRICT,
            UNIQUE(prompt_version, competitor_channel_id, content_format)
        )
    """)
    try:
        c.execute(
            "ALTER TABLE competitor_watch_rules "
            "ADD COLUMN guest_voice_pool TEXT NOT NULL DEFAULT ''"
        )
    except sqlite3.OperationalError:
        pass
    for column_sql in (
        "scan_strategy TEXT NOT NULL DEFAULT 'auto'",
        "last_scan_source TEXT DEFAULT ''",
        "rss_failure_count INTEGER NOT NULL DEFAULT 0",
        "rss_retry_after TEXT DEFAULT ''",
        "fallback_failure_count INTEGER NOT NULL DEFAULT 0",
        "last_fallback_at TEXT DEFAULT ''",
        "content_format TEXT NOT NULL DEFAULT 'long'",
        "dispatch_mode TEXT NOT NULL DEFAULT 'production'",
    ):
        try:
            c.execute(f"ALTER TABLE competitor_watch_rules ADD COLUMN {column_sql}")
        except sqlite3.OperationalError:
            pass
    legacy_rule_sql = c.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'competitor_watch_rules'"
    ).fetchone()
    if legacy_rule_sql and "UNIQUE(prompt_version, competitor_channel_id)" in str(legacy_rule_sql[0] or ""):
        c.execute("DROP TABLE IF EXISTS competitor_watch_rules_v2")
        c.execute("""
            CREATE TABLE competitor_watch_rules_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                competitor_channel_id INTEGER NOT NULL,
                prompt_version TEXT NOT NULL,
                target_youtube_channel_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'paused',
                publication_mode TEXT NOT NULL DEFAULT 'inherit',
                window_mode TEXT NOT NULL DEFAULT 'learned',
                guest_voice_pool TEXT NOT NULL DEFAULT '',
                manual_windows_json TEXT NOT NULL DEFAULT '[]',
                baseline_complete INTEGER NOT NULL DEFAULT 0,
                baseline_video_count INTEGER NOT NULL DEFAULT 0,
                last_scan_at TEXT DEFAULT '',
                last_success_at TEXT DEFAULT '',
                next_scan_at TEXT DEFAULT '',
                error_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT DEFAULT '',
                scan_strategy TEXT NOT NULL DEFAULT 'auto',
                last_scan_source TEXT DEFAULT '',
                rss_failure_count INTEGER NOT NULL DEFAULT 0,
                rss_retry_after TEXT DEFAULT '',
                fallback_failure_count INTEGER NOT NULL DEFAULT 0,
                last_fallback_at TEXT DEFAULT '',
                content_format TEXT NOT NULL DEFAULT 'long',
                dispatch_mode TEXT NOT NULL DEFAULT 'production',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(competitor_channel_id) REFERENCES competitor_channels(id) ON DELETE CASCADE,
                FOREIGN KEY(target_youtube_channel_id) REFERENCES youtube_channels(id) ON DELETE RESTRICT,
                UNIQUE(prompt_version, competitor_channel_id, content_format)
            )
        """)
        c.execute("""
            INSERT INTO competitor_watch_rules_v2 (
                id, competitor_channel_id, prompt_version, target_youtube_channel_id,
                status, publication_mode, window_mode, guest_voice_pool,
                manual_windows_json, baseline_complete, baseline_video_count,
                last_scan_at, last_success_at, next_scan_at, error_count, last_error,
                scan_strategy, last_scan_source, rss_failure_count, rss_retry_after,
                fallback_failure_count, last_fallback_at, content_format, dispatch_mode,
                created_at, updated_at
            )
            SELECT id, competitor_channel_id, prompt_version, target_youtube_channel_id,
                   status, publication_mode, window_mode, guest_voice_pool,
                   manual_windows_json, baseline_complete, baseline_video_count,
                   last_scan_at, last_success_at, next_scan_at, error_count, last_error,
                   scan_strategy, last_scan_source, rss_failure_count, rss_retry_after,
                   fallback_failure_count, last_fallback_at,
                   COALESCE(content_format, 'long'), COALESCE(dispatch_mode, 'production'),
                   created_at, updated_at
            FROM competitor_watch_rules
        """)
        c.execute("DROP TABLE competitor_watch_rules")
        c.execute("ALTER TABLE competitor_watch_rules_v2 RENAME TO competitor_watch_rules")
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_competitor_rules_due '
        'ON competitor_watch_rules(status, next_scan_at)'
    )
    now_niche = utc_now()
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            analytics_approved INTEGER NOT NULL DEFAULT 0,
            audit_reference TEXT NOT NULL DEFAULT '',
            confirmed_at TEXT NOT NULL DEFAULT '',
            ai_labels_enabled INTEGER NOT NULL DEFAULT 1,
            default_region_code TEXT NOT NULL DEFAULT 'VN',
            default_language_code TEXT NOT NULL DEFAULT 'vi',
            default_market_timezone TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    c.execute(
        "INSERT OR IGNORE INTO niche_v2_settings (id, created_at, updated_at) VALUES (1, ?, ?)",
        (now_niche, now_niche),
    )
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_scans (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE,
            channel_id INTEGER NOT NULL,
            mode TEXT NOT NULL,
            region_code TEXT NOT NULL DEFAULT 'VN',
            language_code TEXT NOT NULL DEFAULT 'vi',
            market_timezone TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
            formats_json TEXT NOT NULL DEFAULT '[]',
            seeds_json TEXT NOT NULL DEFAULT '[]',
            published_within_days INTEGER NOT NULL DEFAULT 120,
            new_channel_max_age_days INTEGER NOT NULL DEFAULT 365,
            small_channel_max_subscribers INTEGER NOT NULL DEFAULT 100000,
            analytics_mode TEXT NOT NULL DEFAULT 'basic',
            formula_version TEXT NOT NULL DEFAULT 'niche-opportunity-v1',
            status TEXT NOT NULL DEFAULT 'queued',
            stage TEXT NOT NULL DEFAULT 'preflight',
            progress INTEGER NOT NULL DEFAULT 0,
            source_status_json TEXT NOT NULL DEFAULT '{}',
            call_ledger_json TEXT NOT NULL DEFAULT '{}',
            checkpoint_json TEXT NOT NULL DEFAULT '{}',
            error TEXT NOT NULL DEFAULT '',
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            quota_reserved INTEGER NOT NULL DEFAULT 0,
            quota_spent INTEGER NOT NULL DEFAULT 0,
            quota_credential_key TEXT NOT NULL DEFAULT '',
            failure_code TEXT NOT NULL DEFAULT '',
            failure_retryable INTEGER NOT NULL DEFAULT 0,
            failed_stage TEXT NOT NULL DEFAULT '',
            completion_kind TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL DEFAULT '',
            finished_at TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(channel_id) REFERENCES youtube_channels(id) ON DELETE RESTRICT
        )
    """)
    for column_definition in (
        "quota_credential_key TEXT NOT NULL DEFAULT ''",
        "failure_code TEXT NOT NULL DEFAULT ''",
        "failure_retryable INTEGER NOT NULL DEFAULT 0",
        "failed_stage TEXT NOT NULL DEFAULT ''",
        "completion_kind TEXT NOT NULL DEFAULT ''",
    ):
        try:
            c.execute(f"ALTER TABLE niche_v2_scans ADD COLUMN {column_definition}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_niche_v2_scans_status "
        "ON niche_v2_scans(status, updated_at DESC)"
    )
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_key TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'complete',
            payload_json TEXT NOT NULL DEFAULT '{}',
            captured_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            FOREIGN KEY(scan_id) REFERENCES niche_v2_scans(id) ON DELETE CASCADE
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_niche_v2_sources_scan ON niche_v2_sources(scan_id)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id TEXT NOT NULL,
            youtube_channel_id TEXT NOT NULL,
            content_format TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            created_at_youtube TEXT NOT NULL DEFAULT '',
            subscriber_count INTEGER,
            hidden_subscriber_count INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            captured_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            FOREIGN KEY(scan_id) REFERENCES niche_v2_scans(id) ON DELETE CASCADE,
            UNIQUE(scan_id, youtube_channel_id, content_format)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_niche_v2_channels_scan ON niche_v2_channels(scan_id)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id TEXT NOT NULL,
            video_id TEXT NOT NULL,
            youtube_channel_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            content_format TEXT NOT NULL DEFAULT 'unknown',
            format_confidence TEXT NOT NULL DEFAULT 'unknown',
            view_count INTEGER NOT NULL DEFAULT 0,
            published_at TEXT NOT NULL DEFAULT '',
            category_id TEXT NOT NULL DEFAULT '',
            language_code TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            captured_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            FOREIGN KEY(scan_id) REFERENCES niche_v2_scans(id) ON DELETE CASCADE,
            UNIQUE(scan_id, video_id, content_format)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_niche_v2_videos_scan ON niche_v2_videos(scan_id, content_format)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_niche_v2_videos_expiry ON niche_v2_videos(expires_at)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_opportunities (
            id TEXT PRIMARY KEY,
            scan_id TEXT NOT NULL,
            topic_key TEXT NOT NULL,
            label TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            content_format TEXT NOT NULL,
            grouping_source TEXT NOT NULL DEFAULT '',
            score REAL,
            raw_score REAL,
            band TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 0,
            trend TEXT NOT NULL DEFAULT '',
            score_hidden_reason TEXT NOT NULL DEFAULT '',
            breakdown_json TEXT NOT NULL DEFAULT '{}',
            sample_video_count INTEGER NOT NULL DEFAULT 0,
            sample_channel_count INTEGER NOT NULL DEFAULT 0,
            shortlisted INTEGER NOT NULL DEFAULT 0,
            user_label TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            handoff_json TEXT NOT NULL DEFAULT '{}',
            captured_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(scan_id) REFERENCES niche_v2_scans(id) ON DELETE CASCADE,
            UNIQUE(scan_id, topic_key, content_format)
        )
    """)
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_niche_v2_opportunities_scan "
        "ON niche_v2_opportunities(scan_id, content_format, score DESC)"
    )
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            opportunity_id TEXT NOT NULL,
            source TEXT NOT NULL,
            evidence_type TEXT NOT NULL,
            video_id TEXT NOT NULL DEFAULT '',
            channel_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            captured_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            FOREIGN KEY(opportunity_id) REFERENCES niche_v2_opportunities(id) ON DELETE CASCADE
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_niche_v2_evidence_opportunity ON niche_v2_evidence(opportunity_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_niche_v2_evidence_expiry ON niche_v2_evidence(expires_at)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_watchlists (
            id TEXT PRIMARY KEY,
            opportunity_id TEXT NOT NULL DEFAULT '',
            topic_key TEXT NOT NULL,
            label TEXT NOT NULL,
            content_format TEXT NOT NULL,
            region_code TEXT NOT NULL DEFAULT 'VN',
            language_code TEXT NOT NULL DEFAULT 'vi',
            user_label TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            last_refresh_scan_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(topic_key, content_format, region_code, language_code)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_quota_ledger (
            period_key TEXT NOT NULL,
            channel_id INTEGER NOT NULL,
            used_units INTEGER NOT NULL DEFAULT 0,
            reserved_units INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(period_key, channel_id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_credential_quota_ledger (
            period_key TEXT NOT NULL,
            credential_key TEXT NOT NULL,
            used_units INTEGER NOT NULL DEFAULT 0,
            reserved_units INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(period_key, credential_key)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS niche_v2_api_cache (
            cache_key TEXT PRIMARY KEY,
            endpoint TEXT NOT NULL,
            response_json TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_niche_v2_cache_expiry ON niche_v2_api_cache(expires_at)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS competitor_source_videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            competitor_channel_id INTEGER NOT NULL,
            youtube_video_id TEXT NOT NULL,
            url TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            published_at TEXT NOT NULL,
            discovered_at TEXT NOT NULL,
            is_baseline INTEGER NOT NULL DEFAULT 0,
            content_type TEXT NOT NULL DEFAULT 'unknown',
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            eligibility_status TEXT NOT NULL DEFAULT 'metadata_pending',
            exclusion_reason TEXT DEFAULT '',
            discovery_source TEXT DEFAULT '',
            published_at_confidence TEXT NOT NULL DEFAULT 'unknown',
            metadata_checked_at TEXT DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            voice_profile_status TEXT NOT NULL DEFAULT 'not_analyzed',
            voice_profile_json TEXT NOT NULL DEFAULT '{}',
            voice_profile_version TEXT NOT NULL DEFAULT '',
            voice_profile_updated_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(competitor_channel_id) REFERENCES competitor_channels(id) ON DELETE CASCADE,
            UNIQUE(competitor_channel_id, youtube_video_id)
        )
    """)
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_competitor_source_published '
        'ON competitor_source_videos(competitor_channel_id, published_at DESC)'
    )
    for column_sql in (
        "content_type TEXT NOT NULL DEFAULT 'unknown'",
        "duration_seconds INTEGER NOT NULL DEFAULT 0",
        "eligibility_status TEXT NOT NULL DEFAULT 'metadata_pending'",
        "exclusion_reason TEXT DEFAULT ''",
        "discovery_source TEXT DEFAULT ''",
        "published_at_confidence TEXT NOT NULL DEFAULT 'unknown'",
        "metadata_checked_at TEXT DEFAULT ''",
        "voice_profile_status TEXT NOT NULL DEFAULT 'not_analyzed'",
        "voice_profile_json TEXT NOT NULL DEFAULT '{}'",
        "voice_profile_version TEXT NOT NULL DEFAULT ''",
        "voice_profile_updated_at TEXT NOT NULL DEFAULT ''",
    ):
        try:
            c.execute(f"ALTER TABLE competitor_source_videos ADD COLUMN {column_sql}")
        except sqlite3.OperationalError:
            pass
    c.execute("""
        CREATE TABLE IF NOT EXISTS competitor_dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_video_id INTEGER NOT NULL,
            watch_rule_id INTEGER NOT NULL,
            prompt_version TEXT NOT NULL,
            system_job_id TEXT DEFAULT '',
            video_id INTEGER,
            status TEXT NOT NULL DEFAULT 'reserved',
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(source_video_id) REFERENCES competitor_source_videos(id) ON DELETE CASCADE,
            FOREIGN KEY(watch_rule_id) REFERENCES competitor_watch_rules(id) ON DELETE CASCADE,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE SET NULL,
            UNIQUE(source_video_id, prompt_version)
        )
    """)
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_competitor_dispatch_rule '
        'ON competitor_dispatches(watch_rule_id, created_at DESC)'
    )
    c.execute("""
        CREATE TABLE IF NOT EXISTS video_cast_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            role_key TEXT NOT NULL,
            speaker_key TEXT NOT NULL,
            speaker_name TEXT NOT NULL DEFAULT '',
            voice_id TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 0,
            match_score REAL NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'auto',
            manifest_json TEXT NOT NULL DEFAULT '{}',
            casting_version INTEGER NOT NULL DEFAULT 1,
            manifest_hash TEXT NOT NULL DEFAULT '',
            approval_status TEXT NOT NULL DEFAULT 'legacy',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE,
            UNIQUE(video_id, speaker_key)
        )
    """)
    for column_sql in (
        "casting_version INTEGER NOT NULL DEFAULT 1",
        "manifest_hash TEXT NOT NULL DEFAULT ''",
        "approval_status TEXT NOT NULL DEFAULT 'legacy'",
    ):
        try:
            c.execute(f"ALTER TABLE video_cast_assignments ADD COLUMN {column_sql}")
        except sqlite3.OperationalError:
            pass
    c.execute("""
        CREATE TABLE IF NOT EXISTS speaker_voice_registry (
            prompt_version TEXT NOT NULL,
            speaker_key TEXT NOT NULL,
            speaker_name TEXT NOT NULL DEFAULT '',
            voice_id TEXT NOT NULL,
            profile_signature TEXT NOT NULL DEFAULT '',
            last_video_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(prompt_version, speaker_key),
            FOREIGN KEY(last_video_id) REFERENCES videos(id) ON DELETE SET NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS video_quality_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            system_job_id TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL,
            checks_json TEXT NOT NULL DEFAULT '{}',
            repair_stage TEXT DEFAULT '',
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE CASCADE,
            UNIQUE(video_id, attempt)
        )
    """)
    c.execute(
        'CREATE INDEX IF NOT EXISTS idx_video_quality_status '
        'ON video_quality_reviews(status, updated_at DESC)'
    )

    c.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
    """)
    c.execute(
        "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
        (PUBLISH_PIPELINE_V1_MIGRATION, utc_now()),
    )
    c.execute("""
        CREATE TABLE IF NOT EXISTS channel_schedule_reservations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            youtube_channel_id INTEGER NOT NULL,
            workflow_id TEXT NOT NULL UNIQUE,
            scheduled_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'reserved',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(youtube_channel_id) REFERENCES youtube_channels(id) ON DELETE CASCADE,
            FOREIGN KEY(workflow_id) REFERENCES youtube_publish_workflows(id) ON DELETE CASCADE
        )
    """)
    c.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_channel_schedule_reservations_active
        ON channel_schedule_reservations(youtube_channel_id, scheduled_at)
        WHERE status IN ('reserved', 'scheduled')
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS comfyui_workflow_profiles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            base_url TEXT NOT NULL,
            workflow_json TEXT NOT NULL,
            node_mappings_json TEXT NOT NULL DEFAULT '{}',
            max_concurrency INTEGER NOT NULL DEFAULT 1,
            min_width INTEGER NOT NULL DEFAULT 1024,
            min_height INTEGER NOT NULL DEFAULT 576,
            timeout_seconds INTEGER NOT NULL DEFAULT 900,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    c.execute('''
        CREATE TABLE IF NOT EXISTS channel_trust_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_db_id INTEGER NOT NULL REFERENCES youtube_channels(id) ON DELETE CASCADE,
            niche_keywords TEXT NOT NULL DEFAULT '[]',
            target_channels TEXT NOT NULL DEFAULT '[]',
            warmup_phase TEXT NOT NULL DEFAULT 'idle',
            phase_started_at TEXT DEFAULT '',
            daily_watch_target INTEGER DEFAULT 5,
            daily_search_target INTEGER DEFAULT 3,
            daily_like_target INTEGER DEFAULT 3,
            daily_comment_target INTEGER DEFAULT 0,
            daily_subscribe_target INTEGER DEFAULT 0,
            min_watch_minutes INTEGER DEFAULT 10,
            branding_checklist TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'draft',
            total_videos_watched INTEGER DEFAULT 0,
            total_searches INTEGER DEFAULT 0,
            total_likes INTEGER DEFAULT 0,
            total_comments INTEGER DEFAULT 0,
            total_subscriptions INTEGER DEFAULT 0,
            trust_score_estimated INTEGER DEFAULT 0,
            legacy_trust_score_estimated INTEGER DEFAULT 0,
            mode TEXT NOT NULL DEFAULT 'automated',
            requires_review INTEGER NOT NULL DEFAULT 0,
            profile_readiness_json TEXT NOT NULL DEFAULT '{}',
            channel_readiness_json TEXT NOT NULL DEFAULT '{}',
            profile_readiness_pct INTEGER NOT NULL DEFAULT 0,
            channel_readiness_pct INTEGER NOT NULL DEFAULT 0,
            readiness_state TEXT NOT NULL DEFAULT 'needs_attention',
            profile_baseline_json TEXT NOT NULL DEFAULT '{}',
            approved_sources TEXT NOT NULL DEFAULT '[]',
            reminder_enabled INTEGER NOT NULL DEFAULT 0,
            reminder_time_local TEXT DEFAULT '',
            last_readiness_check_at TEXT DEFAULT '',
            error_message TEXT DEFAULT '',
            last_session_at TEXT DEFAULT '',
            last_attempt_at TEXT DEFAULT '',
            next_run_at TEXT DEFAULT '',
            schedule_persona TEXT NOT NULL DEFAULT 'circadian_standard',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(channel_db_id)
        )
    ''')

    for column_definition in (
        "min_watch_minutes INTEGER DEFAULT 10",
        "last_attempt_at TEXT DEFAULT ''",
        "next_run_at TEXT DEFAULT ''",
        "legacy_trust_score_estimated INTEGER DEFAULT 0",
        "mode TEXT NOT NULL DEFAULT 'guided'",
        "requires_review INTEGER NOT NULL DEFAULT 0",
        "profile_readiness_json TEXT NOT NULL DEFAULT '{}'",
        "channel_readiness_json TEXT NOT NULL DEFAULT '{}'",
        "profile_readiness_pct INTEGER NOT NULL DEFAULT 0",
        "channel_readiness_pct INTEGER NOT NULL DEFAULT 0",
        "readiness_state TEXT NOT NULL DEFAULT 'needs_attention'",
        "profile_baseline_json TEXT NOT NULL DEFAULT '{}'",
        "approved_sources TEXT NOT NULL DEFAULT '[]'",
        "reminder_enabled INTEGER NOT NULL DEFAULT 0",
        "reminder_time_local TEXT DEFAULT ''",
        "last_readiness_check_at TEXT DEFAULT ''",
        "schedule_persona TEXT NOT NULL DEFAULT 'circadian_standard'",
    ):
        try:
            c.execute(f"ALTER TABLE channel_trust_plans ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass

    c.execute('''
        CREATE TABLE IF NOT EXISTS trust_activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id INTEGER NOT NULL REFERENCES channel_trust_plans(id) ON DELETE CASCADE,
            activity_type TEXT NOT NULL,
            target_url TEXT DEFAULT '',
            target_title TEXT DEFAULT '',
            duration_seconds REAL DEFAULT 0,
            detail_json TEXT DEFAULT '{}',
            success INTEGER DEFAULT 1,
            error_message TEXT DEFAULT '',
            activity_source TEXT NOT NULL DEFAULT 'system_verified',
            executed_at TEXT NOT NULL
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS trust_video_chats (
            youtube_video_id TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            chat_url TEXT NOT NULL,
            linked_video_id INTEGER REFERENCES videos(id) ON DELETE SET NULL,
            context_source TEXT NOT NULL DEFAULT 'trust_created',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_used_at TEXT NOT NULL,
            PRIMARY KEY (youtube_video_id, prompt_version)
        )
    ''')
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_trust_video_chats_last_used "
        "ON trust_video_chats(last_used_at DESC)"
    )

    try:
        c.execute(
            "ALTER TABLE trust_activity_log ADD COLUMN "
            "activity_source TEXT NOT NULL DEFAULT 'system_verified'"
        )
    except sqlite3.OperationalError:
        pass

    c.execute('''
        CREATE TABLE IF NOT EXISTS trust_guided_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id INTEGER NOT NULL REFERENCES channel_trust_plans(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'ready',
            agenda_json TEXT NOT NULL DEFAULT '{}',
            checklist_json TEXT NOT NULL DEFAULT '{}',
            notes TEXT DEFAULT '',
            started_at TEXT DEFAULT '',
            completed_at TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    ''')
    c.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS idx_trust_guided_session_active
        ON trust_guided_sessions(plan_id)
        WHERE status IN ('ready', 'in_progress')
    ''')
    c.execute('''
        CREATE INDEX IF NOT EXISTS idx_trust_guided_session_history
        ON trust_guided_sessions(plan_id, created_at DESC)
    ''')

    c.execute('''
        CREATE INDEX IF NOT EXISTS idx_trust_activity_plan
        ON trust_activity_log(plan_id, executed_at DESC)
    ''')
    c.execute('''
        CREATE INDEX IF NOT EXISTS idx_trust_activity_daily
        ON trust_activity_log(plan_id, success, executed_at, activity_type)
    ''')
    c.execute('''
        DELETE FROM trust_activity_log
        WHERE NOT EXISTS (
            SELECT 1 FROM channel_trust_plans
            WHERE channel_trust_plans.id = trust_activity_log.plan_id
        )
    ''')
    _migrate_trust_builder_guided_mode(conn)
    _migrate_trust_builder_automation_restore(conn)

    c.execute('''
        CREATE TABLE IF NOT EXISTS trust_safety_blacklist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_type TEXT NOT NULL,
            entry_value TEXT NOT NULL,
            normalized_value TEXT NOT NULL,
            reason TEXT DEFAULT '',
            is_custom INTEGER DEFAULT 0,
            is_enabled INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(entry_type, normalized_value)
        )
    ''')
    c.execute('''
        CREATE INDEX IF NOT EXISTS idx_trust_safety_lookup
        ON trust_safety_blacklist(entry_type, is_enabled, normalized_value)
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS trust_safety_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    ''')

    _migrate_fb_crossposter_queue_composite_unique(conn)
    _migrate_fb_crossposter_meta_state(conn)
    _migrate_channel_schedule_reservations_partial_unique(conn)
    _migrate_channel_publication_slots_15m_grid(conn)
    _remove_legacy_niche_research_schema(conn)
    _migrate_niche_single_format(conn)
    _remove_orphan_video_dependencies(conn)
    _clean_existing_scripts_with_sanitizer(conn)
    conn.commit()
    conn.close()


def _remove_legacy_niche_research_schema(conn: sqlite3.Connection) -> None:
    """Drop the retired Niche Research schema without silently deleting history."""
    applied = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?",
        (NICHE_LEGACY_REMOVAL_V1_MIGRATION,),
    ).fetchone()
    if applied:
        return

    data_tables = (
        "niche_research_sessions",
        "niche_research_candidates",
        "niche_research_evidence",
        "niche_research_channel_snapshots",
    )
    blockers: dict[str, int] = {}
    for table_name in data_tables:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        if not exists:
            continue
        row_count = int(conn.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()[0])
        if row_count:
            blockers[table_name] = row_count

    legacy_jobs = int(
        conn.execute(
            "SELECT COUNT(*) FROM system_jobs WHERE job_type = 'niche_research'"
        ).fetchone()[0]
    )
    if legacy_jobs:
        blockers["system_jobs:niche_research"] = legacy_jobs
    if blockers:
        summary = ", ".join(f"{name}={count}" for name, count in sorted(blockers.items()))
        raise RuntimeError(
            "Không thể xóa Niche Research legacy vì vẫn còn dữ liệu cần bảo toàn: "
            f"{summary}"
        )

    for table_name in (
        "niche_research_evidence",
        "niche_research_channel_snapshots",
        "niche_research_candidates",
        "niche_research_sessions",
        "niche_research_settings",
    ):
        conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
    conn.execute(
        "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
        (NICHE_LEGACY_REMOVAL_V1_MIGRATION, utc_now()),
    )


def _migrate_niche_single_format(conn: sqlite3.Connection) -> None:
    """Remove unsupported multi-format scans without deleting user-owned state."""
    applied = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?",
        (NICHE_SINGLE_FORMAT_V1_MIGRATION,),
    ).fetchone()
    if applied:
        return

    rows = conn.execute(
        "SELECT id, job_id, status, formats_json FROM niche_v2_scans"
    ).fetchall()
    candidates: list[tuple[str, str]] = []
    blockers: list[str] = []
    for scan_id_value, job_id_value, status_value, formats_json in rows:
        try:
            formats = json.loads(formats_json or "[]")
        except (TypeError, json.JSONDecodeError):
            formats = []
        clean_formats = {
            str(value) for value in formats if str(value) in {"long", "shorts"}
        } if isinstance(formats, list) else set()
        if len(clean_formats) <= 1:
            continue
        scan_id = str(scan_id_value)
        status = str(status_value or "")
        if status not in {"failed", "cancelled", "completed"}:
            blockers.append(f"{scan_id}:{status or 'unknown'}")
            continue
        user_state = conn.execute(
            """
            SELECT 1
            FROM niche_v2_opportunities
            WHERE scan_id = ? AND (
                shortlisted = 1 OR TRIM(user_label) <> '' OR TRIM(notes) <> ''
                OR TRIM(handoff_json) NOT IN ('', '{}')
            )
            LIMIT 1
            """,
            (scan_id,),
        ).fetchone()
        watchlist_state = conn.execute(
            """
            SELECT 1
            FROM niche_v2_watchlists w
            WHERE w.last_refresh_scan_id = ?
               OR w.opportunity_id IN (
                    SELECT id FROM niche_v2_opportunities WHERE scan_id = ?
               )
            LIMIT 1
            """,
            (scan_id, scan_id),
        ).fetchone()
        if user_state or watchlist_state:
            blockers.append(f"{scan_id}:user_data")
            continue
        candidates.append((scan_id, str(job_id_value or "")))

    if blockers:
        raise RuntimeError(
            "Không thể xóa scan Niche hai-format vì có trạng thái cần bảo toàn: "
            + ", ".join(sorted(blockers))
        )

    for scan_id, job_id in candidates:
        conn.execute(
            """
            DELETE FROM niche_v2_evidence
            WHERE opportunity_id IN (
                SELECT id FROM niche_v2_opportunities WHERE scan_id = ?
            )
            """,
            (scan_id,),
        )
        conn.execute("DELETE FROM niche_v2_opportunities WHERE scan_id = ?", (scan_id,))
        conn.execute("DELETE FROM niche_v2_videos WHERE scan_id = ?", (scan_id,))
        conn.execute("DELETE FROM niche_v2_channels WHERE scan_id = ?", (scan_id,))
        conn.execute("DELETE FROM niche_v2_sources WHERE scan_id = ?", (scan_id,))
        conn.execute("DELETE FROM niche_v2_scans WHERE id = ?", (scan_id,))
        if job_id:
            conn.execute("DELETE FROM system_jobs WHERE id = ?", (job_id,))
    conn.execute(
        "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
        (NICHE_SINGLE_FORMAT_V1_MIGRATION, utc_now()),
    )


def _migrate_channel_publication_slots_15m_grid(conn: sqlite3.Connection) -> None:
    """Migrate legacy publication slots to YouTube's 15-minute grid."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, publication_slots_json FROM youtube_channels "
        "WHERE publication_slots_json IS NOT NULL AND publication_slots_json != ''"
    )
    rows = cursor.fetchall()
    for channel_id, slots_raw in rows:
        try:
            slots = json.loads(slots_raw or "[]")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(slots, list):
            continue
        modified = False
        new_slots = []
        seen = set()
        for slot in slots:
            if not isinstance(slot, dict) or "time" not in slot:
                continue
            day = slot.get("day", -1)
            time_str = str(slot.get("time") or "").strip()
            match = re.match(r"^(\d{1,2}):(\d{2})$", time_str)
            if not match:
                new_slots.append(slot)
                continue
            hour, minute = int(match.group(1)), int(match.group(2))
            if minute not in (0, 15, 30, 45):
                snapped_minute = int(round(minute / 15.0) * 15)
                if snapped_minute >= 60:
                    hour = (hour + 1) % 24
                    snapped_minute = 0
                snapped_time = f"{hour:02d}:{snapped_minute:02d}"
                modified = True
            else:
                snapped_time = f"{hour:02d}:{minute:02d}"
            key = (day, snapped_time)
            if key not in seen:
                seen.add(key)
                new_slots.append({"day": day, "time": snapped_time})
        if modified:
            cursor.execute(
                "UPDATE youtube_channels SET publication_slots_json = ? WHERE id = ?",
                (
                    json.dumps(new_slots, ensure_ascii=False, separators=(",", ":")),
                    channel_id,
                ),
            )
            logger.info(
                "Migrated channel %s publication slots to 15m grid: %s",
                channel_id,
                new_slots,
            )

    cursor.execute(
        "SELECT id, scheduled_at FROM channel_schedule_reservations "
        "WHERE status = 'reserved'"
    )
    for reservation_id, scheduled_at in cursor.fetchall():
        try:
            parsed = dt.datetime.fromisoformat(
                str(scheduled_at).replace("Z", "+00:00")
            )
            remainder = (parsed.minute * 60 + parsed.second) % 900
            if remainder == 0:
                continue
            if remainder < 450:
                snapped = parsed - dt.timedelta(seconds=remainder)
            else:
                snapped = parsed + dt.timedelta(seconds=900 - remainder)
            snapped_at = snapped.replace(microsecond=0).isoformat()
            cursor.execute(
                "UPDATE channel_schedule_reservations SET scheduled_at = ? "
                "WHERE id = ?",
                (snapped_at, reservation_id),
            )
            logger.info(
                "Migrated reservation %s scheduled_at from %s to %s",
                reservation_id,
                scheduled_at,
                snapped_at,
            )
        except Exception:
            pass


def _clean_existing_scripts_with_sanitizer(conn: sqlite3.Connection) -> None:
    try:
        from nexus_engine.services.chatgpt_worker import sanitize_generated_script
        cursor = conn.cursor()
        cursor.execute("SELECT id, generated_script FROM videos WHERE length(generated_script) > 0")
        rows = cursor.fetchall()
        for video_id, script in rows:
            cleaned = sanitize_generated_script(script)
            if cleaned != script:
                cursor.execute(
                    "UPDATE videos SET generated_script = ? WHERE id = ?",
                    (cleaned, video_id),
                )
    except Exception as exc:
        import sys
        print(f"Warning: could not run script sanitizer migration: {exc}", file=sys.stderr)


def _migrate_fb_crossposter_queue_composite_unique(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='fb_crossposter_queue'")
    row = c.fetchone()
    if row and row[0] and "youtube_id TEXT UNIQUE" in row[0]:
        c.execute("""
            CREATE TABLE fb_crossposter_queue_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_page_id TEXT DEFAULT '',
                youtube_id TEXT NOT NULL,
                youtube_url TEXT NOT NULL,
                original_title TEXT NOT NULL,
                original_description TEXT DEFAULT '',
                original_tags_json TEXT DEFAULT '[]',
                thumbnail_url TEXT DEFAULT '',
                youtube_upload_date TEXT DEFAULT '',
                fb_title TEXT DEFAULT '',
                fb_description TEXT DEFAULT '',
                fb_description_source TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                scheduled_publish_time INTEGER DEFAULT 0,
                fb_post_id TEXT DEFAULT '',
                error_message TEXT DEFAULT '',
                sort_order INTEGER DEFAULT 0,
                file_size_bytes INTEGER DEFAULT 0,
                meta_published INTEGER,
                meta_video_status TEXT DEFAULT '',
                meta_scheduled_publish_time INTEGER DEFAULT 0,
                meta_status_json TEXT DEFAULT '{}',
                meta_verified_at TEXT DEFAULT '',
                meta_state TEXT DEFAULT '',
                meta_state_since TEXT DEFAULT '',
                meta_error_message TEXT DEFAULT '',
                upload_session_id TEXT DEFAULT '',
                upload_video_id TEXT DEFAULT '',
                upload_phase TEXT DEFAULT '',
                upload_retry_count INTEGER DEFAULT 0,
                upload_next_retry_at TEXT DEFAULT '',
                previous_fb_post_id TEXT DEFAULT '',
                cleanup_status TEXT DEFAULT '',
                repair_history_json TEXT DEFAULT '[]',
                created_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                UNIQUE(youtube_id, target_page_id)
            )
        """)
        c.execute("""
            INSERT OR IGNORE INTO fb_crossposter_queue_migrated (
                id, target_page_id, youtube_id, youtube_url, original_title, original_description,
                original_tags_json, thumbnail_url, youtube_upload_date, fb_title, fb_description,
                fb_description_source, status, scheduled_publish_time, fb_post_id, error_message,
                sort_order, file_size_bytes,
                created_at, updated_at
            )
            SELECT 
                id, target_page_id, youtube_id, youtube_url, original_title, original_description,
                original_tags_json, thumbnail_url, youtube_upload_date, fb_title, fb_description,
                fb_description_source, status, scheduled_publish_time, fb_post_id, error_message,
                sort_order, file_size_bytes,
                created_at, updated_at
            FROM fb_crossposter_queue
        """)
        c.execute("DROP TABLE fb_crossposter_queue")
        c.execute("ALTER TABLE fb_crossposter_queue_migrated RENAME TO fb_crossposter_queue")
        c.execute("CREATE INDEX IF NOT EXISTS idx_fb_crossposter_queue_status ON fb_crossposter_queue(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_fb_crossposter_queue_sort ON fb_crossposter_queue(sort_order)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_fb_queue_page_status ON fb_crossposter_queue(target_page_id, status, scheduled_publish_time)")


def _migrate_fb_crossposter_meta_state(conn: sqlite3.Connection) -> None:
    """Add Meta verification fields and enforce one active slot per Fanpage."""
    c = conn.cursor()
    for column_definition in (
        "meta_published INTEGER",
        "meta_video_status TEXT DEFAULT ''",
        "meta_scheduled_publish_time INTEGER DEFAULT 0",
        "meta_status_json TEXT DEFAULT '{}'",
        "meta_verified_at TEXT DEFAULT ''",
        "meta_state TEXT DEFAULT ''",
        "meta_state_since TEXT DEFAULT ''",
        "meta_error_message TEXT DEFAULT ''",
        "upload_session_id TEXT DEFAULT ''",
        "upload_video_id TEXT DEFAULT ''",
        "upload_phase TEXT DEFAULT ''",
        "upload_retry_count INTEGER DEFAULT 0",
        "upload_next_retry_at TEXT DEFAULT ''",
        "previous_fb_post_id TEXT DEFAULT ''",
        "cleanup_status TEXT DEFAULT ''",
        "repair_history_json TEXT DEFAULT '[]'",
    ):
        try:
            c.execute(f"ALTER TABLE fb_crossposter_queue ADD COLUMN {column_definition}")
        except sqlite3.OperationalError:
            pass

    active_statuses = (
        "scheduled",
        "downloading",
        "uploading",
        "verifying",
        "processing",
        "retryable",
        "meta_scheduled",
        "schedule_mismatch",
        "stalled",
    )
    placeholders = ",".join("?" for _ in active_statuses)
    duplicate_groups = c.execute(
        f"""
        SELECT COALESCE(target_page_id, '') AS page_id, scheduled_publish_time
        FROM fb_crossposter_queue
        WHERE scheduled_publish_time > 0 AND status IN ({placeholders})
        GROUP BY COALESCE(target_page_id, ''), scheduled_publish_time
        HAVING COUNT(*) > 1
        """,
        active_statuses,
    ).fetchall()
    for page_id, scheduled_time in duplicate_groups:
        duplicate_rows = c.execute(
            f"""
            SELECT id, COALESCE(fb_post_id, '')
            FROM fb_crossposter_queue
            WHERE COALESCE(target_page_id, '') = ?
              AND scheduled_publish_time = ?
              AND status IN ({placeholders})
            ORDER BY CASE WHEN COALESCE(fb_post_id, '') != '' THEN 0 ELSE 1 END, id
            """,
            (page_id, scheduled_time, *active_statuses),
        ).fetchall()
        for item_id, fb_post_id in duplicate_rows[1:]:
            if fb_post_id:
                c.execute(
                    """
                    UPDATE fb_crossposter_queue
                    SET status = 'error',
                        error_message = 'Trùng thời điểm đăng; cần đồng bộ lại trạng thái Meta'
                    WHERE id = ?
                    """,
                    (item_id,),
                )
            else:
                c.execute(
                    """
                    UPDATE fb_crossposter_queue
                    SET status = 'pending', scheduled_publish_time = 0,
                        error_message = 'Đã trả về hàng đợi vì trùng thời điểm đăng'
                    WHERE id = ?
                    """,
                    (item_id,),
                )

    c.execute("DROP INDEX IF EXISTS idx_fb_queue_unique_active_slot")
    c.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_fb_queue_unique_active_slot
        ON fb_crossposter_queue(COALESCE(target_page_id, ''), scheduled_publish_time)
        WHERE scheduled_publish_time > 0
          AND status IN (
              'scheduled', 'downloading', 'uploading', 'verifying', 'processing',
              'retryable', 'meta_scheduled', 'schedule_mismatch', 'stalled'
          )
        """
    )


def _migrate_fb_crossposter_token_storage(conn: sqlite3.Connection) -> None:
    """Move legacy plaintext Page tokens into the user-bound DPAPI column."""
    from nexus_engine.services.secret_store import encrypt_secret

    rows = conn.execute(
        "SELECT id, target_access_token, target_access_token_encrypted "
        "FROM fb_crossposter_settings"
    ).fetchall()
    for row_id, plaintext_token, encrypted_token in rows:
        plaintext = str(plaintext_token or "").strip()
        encrypted = str(encrypted_token or "").strip()
        if plaintext and not encrypted:
            encrypted = encrypt_secret(plaintext)
        if plaintext or encrypted != str(encrypted_token or ""):
            conn.execute(
                "UPDATE fb_crossposter_settings "
                "SET target_access_token = '', target_access_token_encrypted = ? "
                "WHERE id = ?",
                (encrypted, row_id),
            )


def _migrate_youtube_channel_proxy_storage(conn: sqlite3.Connection) -> None:
    """Move legacy plaintext GPM proxy credentials into a DPAPI column."""
    from nexus_engine.services.secret_store import decrypt_secret, encrypt_secret

    rows = conn.execute(
        "SELECT id, gpm_proxy_info, gpm_proxy_info_encrypted FROM youtube_channels"
    ).fetchall()
    for row_id, plaintext_proxy, encrypted_proxy in rows:
        plaintext = str(plaintext_proxy or "").strip()
        encrypted = str(encrypted_proxy or "").strip()
        if encrypted:
            # Fail startup before workers run if an existing value cannot be recovered.
            decrypt_secret(encrypted)
        elif plaintext:
            encrypted = encrypt_secret(plaintext)
            if decrypt_secret(encrypted) != plaintext:
                raise RuntimeError("Không thể xác minh proxy GPM sau khi mã hóa DPAPI.")
        if plaintext or encrypted != str(encrypted_proxy or ""):
            conn.execute(
                "UPDATE youtube_channels "
                "SET gpm_proxy_info = '', gpm_proxy_info_encrypted = ? WHERE id = ?",
                (encrypted, row_id),
            )


def _migrate_trust_builder_guided_mode(conn: sqlite3.Connection) -> None:
    """Preserve legacy history while disabling automated engagement plans."""
    applied = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?",
        (TRUST_READINESS_V1_MIGRATION,),
    ).fetchone()
    if applied:
        return
    now = utc_now()
    conn.execute(
        """
        UPDATE channel_trust_plans
        SET legacy_trust_score_estimated = trust_score_estimated,
            trust_score_estimated = 0,
            mode = 'guided',
            requires_review = 1,
            readiness_state = 'needs_attention',
            status = CASE WHEN status = 'active' THEN 'paused' ELSE status END,
            next_run_at = '',
            updated_at = ?
        """,
        (now,),
    )
    conn.execute(
        """
        UPDATE trust_activity_log
        SET activity_source = 'legacy_automation'
        WHERE activity_source = 'system_verified'
        """
    )
    conn.execute(
        """
        UPDATE system_jobs
        SET status = 'canceled',
            progress = 'Đã hủy khi chuyển sang Guided Readiness',
            error = '',
            cancel_requested = 0,
            finished_at = ?,
            updated_at = ?
        WHERE job_type = 'trust_builder_session'
          AND status IN ('queued', 'running', 'retry_wait', 'paused')
        """,
        (now, now),
    )
    conn.execute(
        "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
        (TRUST_READINESS_V1_MIGRATION, now),
    )


def _migrate_trust_builder_automation_restore(conn: sqlite3.Connection) -> None:
    """Restore legacy automation plans without restarting them or reviving jobs."""
    applied = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?",
        (TRUST_AUTOMATION_RESTORE_V1_MIGRATION,),
    ).fetchone()
    if applied:
        return
    now = utc_now()
    conn.execute(
        """
        UPDATE channel_trust_plans
        SET trust_score_estimated = legacy_trust_score_estimated,
            mode = 'automated',
            requires_review = 0,
            readiness_state = 'legacy_restored',
            status = 'paused',
            next_run_at = '',
            updated_at = ?
        WHERE legacy_trust_score_estimated > 0
        """,
        (now,),
    )
    conn.execute(
        "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
        (TRUST_AUTOMATION_RESTORE_V1_MIGRATION, now),
    )


def _migrate_channel_schedule_reservations_partial_unique(conn: sqlite3.Connection) -> None:
    """Migrate channel_schedule_reservations to use partial unique index for active slots only."""
    c = conn.cursor()
    c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='channel_schedule_reservations'")
    row = c.fetchone()
    if row and row[0] and bool(re.search(r"UNIQUE\s*\(\s*youtube_channel_id\s*,\s*scheduled_at\s*\)", row[0], re.IGNORECASE)):
        c.execute("""
            CREATE TABLE IF NOT EXISTS channel_schedule_reservations_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                youtube_channel_id INTEGER NOT NULL,
                workflow_id TEXT NOT NULL UNIQUE,
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'reserved',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(youtube_channel_id) REFERENCES youtube_channels(id) ON DELETE CASCADE,
                FOREIGN KEY(workflow_id) REFERENCES youtube_publish_workflows(id) ON DELETE CASCADE
            )
        """)
        c.execute("""
            INSERT OR IGNORE INTO channel_schedule_reservations_migrated (
                id, youtube_channel_id, workflow_id, scheduled_at, status, created_at, updated_at
            )
            SELECT id, youtube_channel_id, workflow_id, scheduled_at, status, created_at, updated_at
            FROM channel_schedule_reservations
        """)
        c.execute("DROP TABLE channel_schedule_reservations")
        c.execute("ALTER TABLE channel_schedule_reservations_migrated RENAME TO channel_schedule_reservations")

    c.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_channel_schedule_reservations_active
        ON channel_schedule_reservations(youtube_channel_id, scheduled_at)
        WHERE status IN ('reserved', 'scheduled')
    """)

def _migrate_channel_publication_slots_15m_grid(conn: sqlite3.Connection) -> None:
    """Migrate legacy publication slots to ensure all minutes align with YouTube's 15-minute grid."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, publication_slots_json FROM youtube_channels "
        "WHERE publication_slots_json IS NOT NULL AND publication_slots_json != ''"
    )
    rows = cursor.fetchall()
    for channel_id, slots_raw in rows:
        try:
            slots = json.loads(slots_raw or "[]")
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(slots, list):
            continue
        modified = False
        new_slots = []
        seen = set()
        for slot in slots:
            if not isinstance(slot, dict) or "time" not in slot:
                continue
            day = slot.get("day", -1)
            time_str = str(slot.get("time") or "").strip()
            match = re.match(r"^(\d{1,2}):(\d{2})$", time_str)
            if not match:
                new_slots.append(slot)
                continue
            h, m = int(match.group(1)), int(match.group(2))
            if m not in (0, 15, 30, 45):
                snapped_m = int(round(m / 15.0) * 15)
                if snapped_m >= 60:
                    h = (h + 1) % 24
                    snapped_m = 0
                snapped_time = f"{h:02d}:{snapped_m:02d}"
                modified = True
            else:
                snapped_time = f"{h:02d}:{m:02d}"

            key = (day, snapped_time)
            if key not in seen:
                seen.add(key)
                new_slots.append({"day": day, "time": snapped_time})
        if modified:
            cursor.execute(
                "UPDATE youtube_channels SET publication_slots_json = ? WHERE id = ?",
                (json.dumps(new_slots, ensure_ascii=False, separators=(",", ":")), channel_id),
            )
            logger.info("Migrated channel %s publication slots to 15m grid: %s", channel_id, new_slots)

    # Also update any active 'reserved' reservations that have un-snapped minutes
    cursor.execute("SELECT id, scheduled_at FROM channel_schedule_reservations WHERE status = 'reserved'")
    res_rows = cursor.fetchall()
    for res_id, sched_str in res_rows:
        try:
            parsed = dt.datetime.fromisoformat(str(sched_str).replace("Z", "+00:00"))
            total_sec = parsed.minute * 60 + parsed.second
            rem = total_sec % 900
            if rem != 0:
                if rem < 450:
                    snapped = parsed - dt.timedelta(seconds=rem)
                else:
                    snapped = parsed + dt.timedelta(seconds=(900 - rem))
                snapped_str = snapped.replace(microsecond=0).isoformat()
                cursor.execute(
                    "UPDATE channel_schedule_reservations SET scheduled_at = ? WHERE id = ?",
                    (snapped_str, res_id),
                )
                logger.info("Migrated reservation %s scheduled_at from %s to %s", res_id, sched_str, snapped_str)
        except Exception:
            pass



def save_video(
    url: str,
    title: str,
    transcript: str,
    generated_script: str,
    chat_url: str = '',
    prompt_version: str = '',
    voice_id: str = '',
    voice_name: str = '',
    tts_provider_id: str = 'genmax',
    voice_revision: int = 1,
    voice_snapshot_json: str = '{}',
    production_snapshot_json: str = '{}',
) -> int:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    generated_title = extract_generated_video_title(generated_script)
    c.execute('''
        INSERT INTO videos (
            url, title, transcript, generated_script, created_at, chat_url,
            prompt_version, generated_title, search_text, voice_id, voice_name,
            tts_provider_id, voice_revision, voice_snapshot_json,
            production_snapshot_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        url,
        title,
        transcript,
        generated_script,
        utc_now(),
        chat_url,
        prompt_version,
        generated_title,
        build_video_search_text(url, title, generated_script, generated_title),
        voice_id,
        voice_name,
        tts_provider_id,
        max(1, int(voice_revision or 1)),
        voice_snapshot_json or '{}',
        production_snapshot_json or '{}',
    ))
    video_id = c.lastrowid
    conn.commit()
    conn.close()
    return video_id

def resolve_video_render_engines(video_rows: list[dict], conn: sqlite3.Connection = None) -> list[dict]:
    """Attach render_engine, label, icon, and colors to video dicts."""
    if not video_rows:
        return video_rows

    close_conn = False
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        close_conn = True

    try:
        video_ids = [int(v["id"]) for v in video_rows if "id" in v and v["id"] is not None]
        if not video_ids:
            return video_rows

        placeholders = ",".join("?" * len(video_ids))

        # 1. Fetch relevant artifacts
        art_rows = conn.execute(
            f"""
            SELECT video_id, artifact_type, content_hash
            FROM video_artifacts
            WHERE video_id IN ({placeholders})
              AND (
                artifact_type IN ('flow_media_manifest', 'muse_media_manifest', 'final_mp4')
                OR artifact_type LIKE 'scene:%'
                OR artifact_type LIKE 'muse_%'
              )
            """,
            video_ids,
        ).fetchall()
        art_by_vid: dict[int, list] = {}
        for a in art_rows:
            art_by_vid.setdefault(a["video_id"], []).append(a)

        # 2. Fetch flow projects
        fp_rows = conn.execute(
            f"SELECT video_id, project_url FROM flow_projects WHERE video_id IN ({placeholders})",
            video_ids,
        ).fetchall()
        flow_projects_by_vid = {r["video_id"]: r["project_url"] for r in fp_rows}

        # 3. Fetch recent system jobs
        job_rows = conn.execute(
            f"""
            SELECT video_id, job_type FROM system_jobs
            WHERE video_id IN ({placeholders})
              AND job_type IN ('flow_media_generation', 'muse_media_generation', 'video_render')
            """,
            video_ids,
        ).fetchall()
        jobs_by_vid: dict[int, set[str]] = {}
        for r in job_rows:
            jobs_by_vid.setdefault(r["video_id"], set()).add(r["job_type"])

        for v in video_rows:
            vid = v.get("id")
            v_arts = art_by_vid.get(vid, [])
            art_types = {a["artifact_type"] for a in v_arts}
            v_jobs = jobs_by_vid.get(vid, set())

            is_stock = any(
                a["artifact_type"] == "final_mp4" and str(a["content_hash"]).startswith("stock_")
                for a in v_arts
            )
            has_muse = any("muse" in at for at in art_types) or ("muse_media_generation" in v_jobs)
            has_flow = (
                any("flow" in at for at in art_types)
                or (vid in flow_projects_by_vid)
                or any(at.startswith("scene:") for at in art_types)
                or ("flow_media_generation" in v_jobs)
            )

            if is_stock:
                engine = RENDER_ENGINE_STOCK_VIDEO
            elif has_muse:
                engine = RENDER_ENGINE_MUSE_AI
            elif has_flow:
                engine = RENDER_ENGINE_GOOGLE_FLOW
            else:
                engine = RENDER_ENGINE_DRAFT
                snap_str = v.get("production_snapshot_json")
                if snap_str:
                    try:
                        snap = json.loads(snap_str)
                        mode = (
                            snap.get("render_mode")
                            or (snap.get("image_generation_settings") or {}).get("render_mode")
                            or (snap.get("pipeline") or {}).get("render_mode")
                        )
                        if mode in RENDER_ENGINE_CONFIG:
                            engine = mode
                    except Exception:
                        pass

            cfg = RENDER_ENGINE_CONFIG.get(engine, RENDER_ENGINE_CONFIG[RENDER_ENGINE_DRAFT])
            v["render_engine"] = engine
            v["render_engine_label"] = cfg["label"]
            v["render_engine_icon"] = cfg["icon"]
            v["render_engine_color"] = cfg["color"]
            v["render_engine_bg"] = cfg["bg"]
            v["render_engine_border"] = cfg["border"]
            if vid in flow_projects_by_vid:
                v["flow_project_url"] = flow_projects_by_vid[vid]

        return video_rows
    finally:
        if close_conn:
            conn.close()


def get_all_videos(
    limit: int = 10,
    offset: int = 0,
    is_published: int = None,
    prompt_version: str = None,
    search_query: str = None,
    video_status: str = None,
    render_engine: str = None,
) -> dict:
    if video_status is not None and video_status not in VIDEO_STATUSES:
        raise ValueError("Trạng thái video không hợp lệ.")
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    # Videos imported only to manage comments must not pollute the generated
    # video library. They remain available through publications/comments.
    count_scope_filters = ["COALESCE(source_type, ?) != ?"]
    count_scope_params = [VIDEO_SOURCE_GENERATED, VIDEO_SOURCE_COMMENT_IMPORT]
    if prompt_version is not None:
        count_scope_filters.append('prompt_version = ?')
        count_scope_params.append(prompt_version)
    normalized_query = normalize_search_text(search_query or '')
    if normalized_query:
        count_scope_filters.append(
            "(search_text LIKE ? OR EXISTS ("
            "SELECT 1 FROM video_publications "
            "WHERE video_publications.video_id = videos.id "
            "AND LOWER(video_publications.published_url) LIKE ?))"
        )
        count_scope_params.extend(
            (f'%{normalized_query}%', f'%{normalized_query}%')
        )
    if render_engine:
        re_lower = render_engine.strip().lower()
        if re_lower == RENDER_ENGINE_STOCK_VIDEO:
            count_scope_filters.append("EXISTS (SELECT 1 FROM video_artifacts a WHERE a.video_id = videos.id AND a.artifact_type = 'final_mp4' AND a.content_hash LIKE 'stock_%')")
        elif re_lower == RENDER_ENGINE_MUSE_AI:
            count_scope_filters.append("(EXISTS (SELECT 1 FROM video_artifacts a WHERE a.video_id = videos.id AND a.artifact_type LIKE 'muse_%') OR EXISTS (SELECT 1 FROM system_jobs sj WHERE sj.video_id = videos.id AND sj.job_type = 'muse_media_generation'))")
        elif re_lower == RENDER_ENGINE_GOOGLE_FLOW:
            count_scope_filters.append("((EXISTS (SELECT 1 FROM video_artifacts a WHERE a.video_id = videos.id AND (a.artifact_type = 'flow_media_manifest' OR a.artifact_type LIKE 'scene:%')) OR EXISTS (SELECT 1 FROM flow_projects fp WHERE fp.video_id = videos.id) OR EXISTS (SELECT 1 FROM system_jobs sj WHERE sj.video_id = videos.id AND sj.job_type = 'flow_media_generation')) AND NOT EXISTS (SELECT 1 FROM video_artifacts ma WHERE ma.video_id = videos.id AND ma.artifact_type LIKE 'muse_%'))")
        elif re_lower == RENDER_ENGINE_DRAFT:
            count_scope_filters.append("(NOT EXISTS (SELECT 1 FROM video_artifacts a WHERE a.video_id = videos.id AND a.artifact_type = 'final_mp4' AND a.content_hash LIKE 'stock_%') AND NOT EXISTS (SELECT 1 FROM video_artifacts a WHERE a.video_id = videos.id AND a.artifact_type LIKE 'muse_%') AND NOT EXISTS (SELECT 1 FROM video_artifacts a WHERE a.video_id = videos.id AND (a.artifact_type = 'flow_media_manifest' OR a.artifact_type LIKE 'scene:%')) AND NOT EXISTS (SELECT 1 FROM flow_projects fp WHERE fp.video_id = videos.id))")
    scope_filters = list(count_scope_filters)
    scope_params = list(count_scope_params)
    if video_status is not None:
        scope_filters.append('video_status = ?')
        scope_params.append(video_status)
    scope_clause = (
        f" AND {' AND '.join(scope_filters)}" if scope_filters else ''
    )

    # Counts follow the selected prompt version while remaining independent of
    # the publication-status filter.
    active_scope_clause = (
        f" AND {' AND '.join(count_scope_filters)}"
        if count_scope_filters else ''
    )
    c.execute(
        f'SELECT COUNT(*) FROM videos WHERE is_published = 1 '
        f'AND video_status = ?{active_scope_clause}',
        (VIDEO_STATUS_ACTIVE, *count_scope_params),
    )
    count_published = c.fetchone()[0]
    c.execute(
        f'SELECT COUNT(*) FROM videos WHERE is_published = 0 '
        f'AND video_status = ?{active_scope_clause}',
        (VIDEO_STATUS_ACTIVE, *count_scope_params),
    )
    count_unpublished = c.fetchone()[0]
    c.execute(
        f'SELECT COUNT(*) FROM videos WHERE video_status = ?{active_scope_clause}',
        (VIDEO_STATUS_ERROR, *count_scope_params),
    )
    count_error = c.fetchone()[0]

    filters = []
    params = []
    if is_published is not None:
        filters.append('is_published = ?')
        params.append(is_published)
    filters.extend(scope_filters)
    params.extend(scope_params)

    where_clause = f" WHERE {' AND '.join(filters)}" if filters else ''
    c.execute(f'SELECT COUNT(*) FROM videos{where_clause}', params)
    total = c.fetchone()[0]
    c.execute(
        'SELECT id, url, '
        "COALESCE(NULLIF(generated_title, ''), title) AS title, "
        'created_at, is_published, video_status, chat_url, '
        'prompt_version, voice_id, voice_name, tts_provider_id, '
        'audio_duration_seconds, render_status, publish_status, current_stage, '
        'production_progress, blocking_reason, production_snapshot_json, '
        "COALESCE((SELECT status FROM audio_reviews WHERE video_id = videos.id), '') "
        'AS audio_review_status, '
        'SUBSTR(generated_script, 1, 300) as snippet, '
        "COALESCE((SELECT published_url FROM video_publications "
        "WHERE video_id = videos.id ORDER BY id DESC LIMIT 1), '') "
        'AS published_url, '
        "COALESCE((SELECT youtube_video_id FROM video_publications "
        "WHERE video_id = videos.id ORDER BY id DESC LIMIT 1), '') "
        'AS published_youtube_video_id, '
        "COALESCE((SELECT privacy_status FROM video_publications "
        "WHERE video_id = videos.id ORDER BY id DESC LIMIT 1), '') "
        'AS publication_privacy_status, '
        "COALESCE((SELECT processing_status FROM video_publications "
        "WHERE video_id = videos.id ORDER BY id DESC LIMIT 1), '') "
        'AS publication_processing_status, '
        "COALESCE((SELECT scheduled_at FROM video_publications "
        "WHERE video_id = videos.id ORDER BY id DESC LIMIT 1), '') "
        'AS publication_scheduled_at, '
        'COALESCE('
        'NULLIF((SELECT audio_url FROM audio_tasks WHERE video_id = videos.id), \'\'), '
        'CASE WHEN INSTR(generated_script, \'### [AUDIO]\') > 0 '
        'THEN TRIM(SUBSTR('
        'generated_script, '
        'INSTR(generated_script, \'### [AUDIO]\') + LENGTH(\'### [AUDIO]\')'
        ')) ELSE \'\' END'
        ') AS audio_url '
        f'FROM videos{where_clause} ORDER BY id DESC LIMIT ? OFFSET ?',
        (*params, limit, offset),
    )

    rows = c.fetchall()
    items = [dict(row) for row in rows]
    resolve_video_render_engines(items, conn)
    conn.close()

    return {
        "total": total,
        "count_published": count_published,
        "count_unpublished": count_unpublished,
        "count_error": count_error,
        "items": items
    }


def set_video_status(video_id: int, video_status: str) -> dict | None:
    if video_status not in VIDEO_STATUSES:
        raise ValueError("Trạng thái video không hợp lệ.")

    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM videos WHERE id = ?",
            (video_id,),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        conn.execute(
            "UPDATE videos SET video_status = ? WHERE id = ?",
            (video_status, video_id),
        )
        if video_status == VIDEO_STATUS_ERROR:
            conn.execute(
                '''
                UPDATE system_jobs
                SET status = 'canceled', progress = ?, cancel_requested = 0,
                    finished_at = ?, updated_at = ?
                WHERE video_id = ?
                  AND status IN ('queued', 'retry_wait', 'paused')
                ''',
                ("Đã bỏ qua vì video được đánh dấu Lỗi", now, now, video_id),
            )
            conn.execute(
                '''
                UPDATE system_jobs
                SET progress = ?, cancel_requested = 1, updated_at = ?
                WHERE video_id = ? AND status = 'running'
                ''',
                (
                    "Video đã được đánh dấu Lỗi; sẽ dừng tại điểm an toàn",
                    now,
                    video_id,
                ),
            )
        updated = conn.execute(
            "SELECT * FROM videos WHERE id = ?",
            (video_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return dict(updated)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

def toggle_published(video_id: int, is_published: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    status_row = c.execute(
        "SELECT video_status FROM videos WHERE id = ?",
        (video_id,),
    ).fetchone()
    if status_row and status_row[0] == VIDEO_STATUS_ERROR:
        conn.close()
        raise ValueError(
            "Video đang ở trạng thái Lỗi. Hãy khôi phục trạng thái trước."
        )
    if not is_published:
        publication_count = c.execute(
            "SELECT COUNT(*) FROM video_publications WHERE video_id = ?",
            (video_id,),
        ).fetchone()[0]
        if publication_count:
            conn.close()
            raise ValueError(
                "Video đang có link đã đăng. Hãy xóa liên kết trong menu "
                "Bình luận YouTube để đồng bộ toàn hệ thống."
            )
    c.execute('UPDATE videos SET is_published = ? WHERE id = ?', (is_published, video_id))
    success = c.rowcount > 0
    conn.commit()
    conn.close()
    return success

def get_video(video_id: int) -> dict:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute('SELECT * FROM videos WHERE id = ?', (video_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return None
    item = dict(row)
    resolve_video_render_engines([item], conn)
    conn.close()
    return item


def list_video_identity_candidates() -> list[dict]:
    """Return compact video identities used for exact YouTube-ID matching."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        '''
        SELECT id, url, title, chat_url, prompt_version, video_status, created_at,
               COALESCE(source_type, ?) AS source_type
        FROM videos
        ORDER BY id DESC
        ''',
        (VIDEO_SOURCE_GENERATED,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def reserve_comment_import_video(
    *,
    youtube_channel_id: int,
    youtube_video_id: str,
    published_url: str,
    title: str,
    description: str,
    published_at: str,
    prompt_version: str,
    existing_video_id: int | None = None,
) -> dict:
    """Atomically link or create one legacy video without overwriting context.

    The YouTube video ID is the durable deduplication key. Existing videos and
    Chat URLs always win; repeated bulk imports are therefore idempotent.
    """
    now = utc_now()
    normalized_youtube_id = str(youtube_video_id or "").strip()
    if not normalized_youtube_id:
        raise ValueError("Thiếu YouTube Video ID.")
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        channel = conn.execute(
            "SELECT id FROM youtube_channels WHERE id = ?",
            (youtube_channel_id,),
        ).fetchone()
        if channel is None:
            raise ValueError("Không tìm thấy kênh YouTube.")

        publication = conn.execute(
            "SELECT * FROM video_publications WHERE youtube_video_id = ?",
            (normalized_youtube_id,),
        ).fetchone()
        created_video = False
        created_publication = False
        assigned_channel = False
        if publication is not None:
            publication_channel_id = publication["youtube_channel_id"]
            if (
                publication_channel_id is not None
                and int(publication_channel_id) != int(youtube_channel_id)
            ):
                raise ValueError("Video này đã được liên kết với một kênh khác.")
            if publication_channel_id is None:
                cursor = conn.execute(
                    '''
                    UPDATE video_publications
                    SET youtube_channel_id = ?, published_url = ?,
                        published_title = ?, published_at = ?, updated_at = ?
                    WHERE id = ? AND youtube_channel_id IS NULL
                    ''',
                    (
                        youtube_channel_id,
                        published_url,
                        title,
                        published_at,
                        now,
                        publication["id"],
                    ),
                )
                assigned_channel = cursor.rowcount > 0
            video_id = int(publication["video_id"])
        elif existing_video_id is not None:
            video = conn.execute(
                "SELECT id, video_status FROM videos WHERE id = ?",
                (existing_video_id,),
            ).fetchone()
            if video is None:
                raise ValueError("Không tìm thấy video nội bộ cần liên kết.")
            if video["video_status"] == VIDEO_STATUS_ERROR:
                raise ValueError("Video nội bộ đang ở trạng thái Lỗi.")
            video_id = int(video["id"])
        else:
            search_text = normalize_search_text(
                " ".join((published_url, title, description))
            )
            cursor = conn.execute(
                '''
                INSERT INTO videos (
                    url, title, transcript, generated_script, created_at,
                    is_published, chat_url, prompt_version, generated_title,
                    search_text, voice_id, voice_name, video_status,
                    source_type, description
                ) VALUES (?, ?, '', '', ?, 1, '', ?, ?, ?, '', '', ?, ?, ?)
                ''',
                (
                    published_url,
                    title,
                    now,
                    prompt_version,
                    title,
                    search_text,
                    VIDEO_STATUS_ACTIVE,
                    VIDEO_SOURCE_COMMENT_IMPORT,
                    description,
                ),
            )
            video_id = int(cursor.lastrowid)
            created_video = True

        if publication is None:
            conn.execute(
                '''
                INSERT INTO video_publications (
                    video_id, youtube_channel_id, youtube_video_id,
                    published_url, published_title, published_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (
                    video_id,
                    youtube_channel_id,
                    normalized_youtube_id,
                    published_url,
                    title,
                    published_at,
                    now,
                    now,
                ),
            )
            created_publication = True
        conn.execute(
            '''
            UPDATE videos
            SET is_published = 1,
                prompt_version = CASE
                    WHEN TRIM(COALESCE(prompt_version, '')) = '' THEN ?
                    ELSE prompt_version
                END,
                description = CASE
                    WHEN TRIM(COALESCE(description, '')) = '' THEN ?
                    ELSE description
                END
            WHERE id = ?
            ''',
            (prompt_version, description, video_id),
        )
        video = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
        publication = conn.execute(
            "SELECT * FROM video_publications WHERE youtube_video_id = ?",
            (normalized_youtube_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return {
            "video": dict(video),
            "publication": dict(publication),
            "created_video": created_video,
            "created_publication": created_publication,
            "assigned_channel": assigned_channel,
        }
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def update_comment_import_context(
    video_id: int,
    *,
    transcript: str | None = None,
    description: str | None = None,
) -> dict | None:
    """Fill imported context fields without replacing non-empty saved data."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    assignments = []
    params: list = []
    if transcript is not None:
        assignments.append(
            "transcript = CASE WHEN TRIM(COALESCE(transcript, '')) = '' "
            "THEN ? ELSE transcript END"
        )
        params.append(transcript)
    if description is not None:
        assignments.append(
            "description = CASE WHEN TRIM(COALESCE(description, '')) = '' "
            "THEN ? ELSE description END"
        )
        params.append(description)
    if assignments:
        conn.execute(
            f"UPDATE videos SET {', '.join(assignments)} WHERE id = ?",
            (*params, video_id),
        )
        conn.commit()
    row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def set_video_chat_url_if_empty(video_id: int, chat_url: str) -> dict | None:
    """Persist a newly created Chat exactly once and never overwrite one."""
    normalized_url = str(chat_url or "").strip()
    if not normalized_url:
        raise ValueError("Chat URL không được để trống.")
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            '''
            UPDATE videos
            SET chat_url = ?
            WHERE id = ? AND TRIM(COALESCE(chat_url, '')) = ''
            ''',
            (normalized_url, video_id),
        )
        row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
        conn.execute("COMMIT")
        return dict(row) if row else None
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

def delete_video_with_dependencies(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        video = conn.execute(
            "SELECT * FROM videos WHERE id = ?",
            (video_id,),
        ).fetchone()
        if video is None:
            conn.execute("ROLLBACK")
            return None

        active_job = conn.execute(
            '''
            SELECT id FROM system_jobs
            WHERE video_id = ?
              AND status IN (
                  'queued', 'running', 'processing', 'in_progress',
                  'retry_wait', 'paused'
              )
            LIMIT 1
            ''',
            (video_id,),
        ).fetchone()
        if active_job is not None:
            raise ValueError(
                "Job tạo video đang chạy hoặc chờ xử lý. "
                "Hãy dừng job trước khi xóa."
            )

        active_audio = conn.execute(
            '''
            SELECT task_id FROM audio_tasks
            WHERE video_id = ? AND status IN ('pending', 'processing', 'queued')
            LIMIT 1
            ''',
            (video_id,),
        ).fetchone()
        if active_audio is not None:
            raise ValueError(
                "Video đang có job audio chạy hoặc chờ Genmax. "
                "Hãy đợi job kết thúc trước khi xóa."
            )

        active_publish_workflow = conn.execute(
            '''
            SELECT id FROM youtube_publish_workflows
            WHERE video_id = ?
              AND status IN (
                  'queued', 'running', 'retry_wait', 'waiting', 'processing',
                  'ready_to_schedule', 'browser_upload', 'uploading'
              )
            LIMIT 1
            ''',
            (video_id,),
        ).fetchone()
        if active_publish_workflow is not None:
            raise ValueError(
                "Video đang có workflow xuất bản chạy hoặc chờ xử lý. "
                "Hãy đợi workflow kết thúc trước khi xóa."
            )

        system_jobs = conn.execute(
            "SELECT * FROM system_jobs WHERE video_id = ? ORDER BY created_at",
            (video_id,),
        ).fetchall()
        audio_task = conn.execute(
            "SELECT * FROM audio_tasks WHERE video_id = ?",
            (video_id,),
        ).fetchone()
        audio_review = conn.execute(
            "SELECT * FROM audio_reviews WHERE video_id = ?",
            (video_id,),
        ).fetchone()
        publications = conn.execute(
            "SELECT * FROM video_publications WHERE video_id = ? ORDER BY id",
            (video_id,),
        ).fetchall()
        video_artifacts = conn.execute(
            "SELECT * FROM video_artifacts WHERE video_id = ? ORDER BY id",
            (video_id,),
        ).fetchall()
        publish_workflows = conn.execute(
            "SELECT * FROM youtube_publish_workflows WHERE video_id = ? ORDER BY created_at",
            (video_id,),
        ).fetchall()

        conn.execute(
            "DELETE FROM youtube_publish_workflows WHERE video_id = ?",
            (video_id,),
        )
        conn.execute(
            "DELETE FROM youtube_comments WHERE publication_id IN "
            "(SELECT id FROM video_publications WHERE video_id = ?)",
            (video_id,),
        )
        conn.execute("DELETE FROM video_publications WHERE video_id = ?", (video_id,))
        conn.execute("DELETE FROM system_jobs WHERE video_id = ?", (video_id,))
        conn.execute("DELETE FROM audio_reviews WHERE video_id = ?", (video_id,))
        conn.execute("DELETE FROM script_body_revisions WHERE video_id = ?", (video_id,))
        conn.execute("DELETE FROM audio_tasks WHERE video_id = ?", (video_id,))
        conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    decoded_jobs = [_decode_system_job(row) for row in system_jobs]
    return {
        "video": dict(video),
        "system_jobs": decoded_jobs,
        "system_job_ids": [job["id"] for job in decoded_jobs],
        "audio_task": dict(audio_task) if audio_task else None,
        "audio_review": dict(audio_review) if audio_review else None,
        "video_publications": [dict(row) for row in publications],
        "video_artifacts": [_decode_video_artifact(row) for row in video_artifacts],
        "youtube_publish_workflows": [dict(row) for row in publish_workflows],
    }


def delete_video(video_id: int) -> bool:
    return delete_video_with_dependencies(video_id) is not None


def save_youtube_channel(
    *,
    channel_id: str,
    title: str,
    thumbnail_url: str = "",
    access_token_encrypted: str = "",
    refresh_token_encrypted: str = "",
    token_expiry: str = "",
    scope: str = "",
    oauth_client_id: str = "",
    gpm_profile_id: str = "",
    gpm_profile_name: str = "",
    gpm_proxy_info: str = "",
    interaction_mode: str = "gpm_browser",
    auto_heart: int = 1,
    **extra_fields,
) -> dict:
    from nexus_engine.services.secret_store import encrypt_secret

    now = utc_now()
    encrypted_proxy = encrypt_secret(str(gpm_proxy_info or "").strip())
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        '''
        INSERT INTO youtube_channels (
            channel_id, title, thumbnail_url, access_token_encrypted,
            refresh_token_encrypted, token_expiry, scope, oauth_client_id, status,
            gpm_profile_id, gpm_profile_name, gpm_proxy_info,
            gpm_proxy_info_encrypted, interaction_mode, auto_heart,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'connected', ?, ?, '', ?, ?, ?, ?, ?)
        ON CONFLICT(channel_id) DO UPDATE SET
            title = excluded.title,
            thumbnail_url = excluded.thumbnail_url,
            access_token_encrypted = excluded.access_token_encrypted,
            refresh_token_encrypted = CASE
                WHEN excluded.refresh_token_encrypted = ''
                THEN youtube_channels.refresh_token_encrypted
                ELSE excluded.refresh_token_encrypted
            END,
            token_expiry = excluded.token_expiry,
            scope = excluded.scope,
            oauth_client_id = CASE
                WHEN excluded.refresh_token_encrypted = ''
                    AND youtube_channels.refresh_token_encrypted != ''
                THEN youtube_channels.oauth_client_id
                ELSE excluded.oauth_client_id
            END,
            gpm_profile_id = CASE
                WHEN excluded.gpm_profile_id != '' THEN excluded.gpm_profile_id
                ELSE youtube_channels.gpm_profile_id
            END,
            gpm_profile_name = CASE
                WHEN excluded.gpm_profile_name != '' THEN excluded.gpm_profile_name
                ELSE youtube_channels.gpm_profile_name
            END,
            gpm_proxy_info = '',
            gpm_proxy_info_encrypted = CASE
                WHEN excluded.gpm_proxy_info_encrypted != ''
                THEN excluded.gpm_proxy_info_encrypted
                ELSE youtube_channels.gpm_proxy_info_encrypted
            END,
            status = 'connected',
            updated_at = excluded.updated_at
        ''',
        (
            channel_id,
            title,
            thumbnail_url,
            access_token_encrypted,
            refresh_token_encrypted,
            token_expiry,
            scope,
            str(oauth_client_id or "").strip(),
            gpm_profile_id,
            gpm_profile_name,
            encrypted_proxy,
            interaction_mode,
            auto_heart,
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM youtube_channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    conn.close()
    return _public_youtube_channel(row)


PUBLISH_PIPELINE_V1_MIGRATION = "publish_pipeline_v1"


def _public_youtube_channel(row: sqlite3.Row | dict | None, *, include_tokens: bool = False) -> dict | None:
    if row is None:
        return None
    from nexus_engine.services.secret_store import decrypt_secret

    channel = dict(row)
    encrypted_proxy = str(channel.pop("gpm_proxy_info_encrypted", "") or "").strip()
    legacy_proxy = str(channel.get("gpm_proxy_info") or "").strip()
    channel["gpm_proxy_info"] = decrypt_secret(encrypted_proxy) if encrypted_proxy else legacy_proxy
    channel["has_refresh_token"] = bool(channel.get("refresh_token_encrypted"))
    try:
        slots = json.loads(channel.get("publication_slots_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        slots = []
    channel["publication_slots"] = slots if isinstance(slots, list) else []
    if not include_tokens:
        channel.pop("access_token_encrypted", None)
        channel.pop("refresh_token_encrypted", None)
    return channel


def public_youtube_channel(channel: sqlite3.Row | dict | None) -> dict | None:
    """Return channel metadata without OAuth or proxy credentials."""
    if channel is None:
        return None
    from nexus_engine.services.proxy_utils import parse_proxy_url

    public = dict(channel)
    proxy_info = str(public.pop("gpm_proxy_info", "") or "").strip()
    public.pop("gpm_proxy_info_encrypted", None)
    public.pop("access_token_encrypted", None)
    public.pop("refresh_token_encrypted", None)
    public["gpm_proxy_configured"] = bool(parse_proxy_url(proxy_info))
    return public


def get_youtube_channel(channel_db_id: int, *, include_tokens: bool = False) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM youtube_channels WHERE id = ?", (channel_db_id,)
    ).fetchone()
    conn.close()
    return _public_youtube_channel(row, include_tokens=include_tokens)


def get_youtube_channel_by_channel_id(
    channel_id: str,
    *,
    include_tokens: bool = False,
) -> dict | None:
    """Resolve a connected channel by its stable YouTube channel identifier."""
    normalized_channel_id = str(channel_id or "").strip()
    if not normalized_channel_id:
        return None
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM youtube_channels WHERE channel_id = ?",
        (normalized_channel_id,),
    ).fetchone()
    conn.close()
    return _public_youtube_channel(row, include_tokens=include_tokens)


def list_youtube_channels() -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM youtube_channels ORDER BY title COLLATE NOCASE"
    ).fetchall()
    conn.close()
    return [_public_youtube_channel(row) for row in rows]


def update_youtube_channel(channel_db_id: int, **changes) -> dict | None:
    allowed = {
        "title",
        "thumbnail_url",
        "access_token_encrypted",
        "refresh_token_encrypted",
        "token_expiry",
        "scope",
        "oauth_client_id",
        "status",
        "reply_instruction",
        "auto_mode",
        "daily_reply_limit",
        "reply_interval_minutes",
        "quarter_hour_reply_limit",
        "hourly_reply_limit",
        "video_half_hour_reply_limit",
        "backlog_daily_reply_limit",
        "reply_window_start",
        "reply_window_end",
        "reply_paused",
        "auto_sync",
        "sync_interval_minutes",
        "last_sync_at",
        "gpm_profile_id",
        "gpm_profile_name",
        "gpm_proxy_info",
        "interaction_mode",
        "auto_heart",
        "publication_timezone",
        "publication_slots_json",
        "publication_daily_limit",
        "publication_lead_minutes",
        "publication_paused",
        "public_upload_verified",
    }
    invalid = set(changes) - allowed
    if invalid:
        raise ValueError(f"Unsupported YouTube channel fields: {sorted(invalid)}")
    if not changes:
        return get_youtube_channel(channel_db_id)
    if "gpm_proxy_info" in changes:
        from nexus_engine.services.secret_store import encrypt_secret

        raw_proxy = str(changes.pop("gpm_proxy_info") or "").strip()
        changes["gpm_proxy_info"] = ""
        changes["gpm_proxy_info_encrypted"] = encrypt_secret(raw_proxy)
        allowed.add("gpm_proxy_info_encrypted")
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        f"UPDATE youtube_channels SET {assignments} WHERE id = ?",
        (*changes.values(), channel_db_id),
    )
    conn.commit()
    conn.close()
    return get_youtube_channel(channel_db_id)


def delete_youtube_channel(channel_db_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        publication_ids = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM video_publications WHERE youtube_channel_id = ?",
                (channel_db_id,),
            ).fetchall()
        ]
        if publication_ids:
            placeholders = ",".join("?" for _ in publication_ids)
            conn.execute(
                f"DELETE FROM youtube_comments WHERE publication_id IN ({placeholders})",
                publication_ids,
            )
        video_ids = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT video_id FROM video_publications WHERE youtube_channel_id = ?",
                (channel_db_id,),
            ).fetchall()
        ]
        conn.execute(
            "DELETE FROM video_publications WHERE youtube_channel_id = ?",
            (channel_db_id,),
        )
        cursor = conn.execute("DELETE FROM youtube_channels WHERE id = ?", (channel_db_id,))
        for video_id in video_ids:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM video_publications WHERE video_id = ?", (video_id,)
            ).fetchone()[0]
            if remaining == 0:
                conn.execute("UPDATE videos SET is_published = 0 WHERE id = ?", (video_id,))
        conn.execute("COMMIT")
        return cursor.rowcount > 0
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def save_video_publication(
    *,
    video_id: int,
    youtube_channel_id: int | None,
    youtube_video_id: str,
    published_url: str,
    published_title: str = "",
    published_at: str = "",
    privacy_status: str = "public",
    processing_status: str = "succeeded",
    scheduled_at: str = "",
    artifact_hash: str = "",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        video = conn.execute(
            "SELECT video_status FROM videos WHERE id = ?",
            (video_id,),
        ).fetchone()
        if video is None:
            raise ValueError("Không tìm thấy video nội bộ.")
        if video[0] == VIDEO_STATUS_ERROR:
            raise ValueError(
                "Video đang ở trạng thái Lỗi. Hãy khôi phục trạng thái trước."
            )
        if youtube_channel_id is not None:
            if conn.execute(
                "SELECT 1 FROM youtube_channels WHERE id = ?", (youtube_channel_id,)
            ).fetchone() is None:
                raise ValueError("Không tìm thấy kênh YouTube.")
        existing = conn.execute(
            "SELECT video_id, youtube_channel_id FROM video_publications "
            "WHERE youtube_video_id = ?",
            (youtube_video_id,),
        ).fetchone()
        if existing:
            existing_channel_id = existing[1]
            changes_video = int(existing[0]) != int(video_id)
            changes_assigned_channel = existing_channel_id is not None and (
                youtube_channel_id is None
                or int(existing_channel_id) != int(youtube_channel_id)
            )
            if changes_video or changes_assigned_channel:
                raise ValueError(
                    "Link video đã đăng này đã được gắn với video hoặc kênh khác."
                )
        conn.execute(
            '''
            INSERT INTO video_publications (
                video_id, youtube_channel_id, youtube_video_id, published_url,
                published_title, published_at, privacy_status, processing_status,
                scheduled_at, artifact_hash, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(youtube_video_id) DO UPDATE SET
                video_id = excluded.video_id,
                youtube_channel_id = excluded.youtube_channel_id,
                published_url = excluded.published_url,
                published_title = excluded.published_title,
                published_at = excluded.published_at,
                privacy_status = excluded.privacy_status,
                processing_status = excluded.processing_status,
                scheduled_at = excluded.scheduled_at,
                artifact_hash = excluded.artifact_hash,
                updated_at = excluded.updated_at
            ''',
            (
                video_id,
                youtube_channel_id,
                youtube_video_id,
                published_url,
                published_title,
                published_at,
                privacy_status,
                processing_status,
                scheduled_at,
                artifact_hash,
                now,
                now,
            ),
        )
        conn.execute(
            """
            UPDATE videos
            SET is_published = CASE
                WHEN EXISTS (
                    SELECT 1 FROM video_publications
                    WHERE video_id = ?
                      AND (privacy_status IN ('public', 'unlisted') OR (scheduled_at IS NOT NULL AND scheduled_at != ''))
                ) THEN 1
                WHEN is_published = 1 AND EXISTS (
                    SELECT 1 FROM video_publications WHERE video_id = ?
                ) THEN 1
                ELSE 0
            END
            WHERE id = ?
            """,
            (video_id, video_id, video_id),
        )
        row = conn.execute(
            "SELECT * FROM video_publications WHERE youtube_video_id = ?",
            (youtube_video_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return dict(row)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def list_video_publications(video_id: int | None = None) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    filters = ["videos.video_status = ?"]
    params: list = [VIDEO_STATUS_ACTIVE]
    if video_id is not None:
        filters.append("publications.video_id = ?")
        params.append(video_id)
    where = f"WHERE {' AND '.join(filters)}"
    rows = conn.execute(
        f'''
        SELECT publications.*, channels.channel_id, channels.title AS channel_title,
               videos.chat_url, videos.prompt_version, videos.video_status,
               COALESCE(NULLIF(videos.generated_title, ''), videos.title) AS video_title
        FROM video_publications AS publications
        LEFT JOIN youtube_channels AS channels ON channels.id = publications.youtube_channel_id
        JOIN videos ON videos.id = publications.video_id
        {where}
        ORDER BY publications.created_at DESC
        ''',
        params,
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def list_video_publication_identities() -> list[dict]:
    """Return all publication IDs, including videos marked as error."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        '''
        SELECT publications.id, publications.video_id,
               publications.youtube_channel_id,
               publications.youtube_video_id,
               publications.published_url,
               publications.created_at AS publication_created_at,
               videos.created_at AS video_created_at,
               videos.chat_url, videos.prompt_version, videos.video_status,
               COALESCE(videos.source_type, ?) AS source_type
        FROM video_publications AS publications
        JOIN videos ON videos.id = publications.video_id
        ORDER BY publications.id DESC
        ''',
        (VIDEO_SOURCE_GENERATED,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_video_publication_by_youtube_id(youtube_video_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        '''
        SELECT publications.*, videos.chat_url, videos.prompt_version,
               videos.video_status,
               COALESCE(NULLIF(videos.generated_title, ''), videos.title) AS video_title
        FROM video_publications AS publications
        JOIN videos ON videos.id = publications.video_id
        WHERE publications.youtube_video_id = ?
        ''',
        (youtube_video_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_video_publication(publication_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT video_id FROM video_publications WHERE id = ?", (publication_id,)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return False
        conn.execute("DELETE FROM youtube_comments WHERE publication_id = ?", (publication_id,))
        conn.execute("DELETE FROM video_publications WHERE id = ?", (publication_id,))
        remaining = conn.execute(
            "SELECT COUNT(*) FROM video_publications WHERE video_id = ?", (row[0],)
        ).fetchone()[0]
        if remaining == 0:
            conn.execute("UPDATE videos SET is_published = 0 WHERE id = ?", (row[0],))
        conn.execute("COMMIT")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def upsert_youtube_comment(publication_id: int, comment: dict) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        '''
        INSERT INTO youtube_comments (
            comment_id, thread_id, publication_id, parent_id, author_name,
            author_channel_id, author_avatar_url, text, like_count,
            published_at, source_updated_at, can_reply, total_reply_count,
            risk_level, risk_reason, auto_reply_priority, auto_reply_reason,
            status, reply_youtube_id, reply_text, reply_published_at,
            synced_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(comment_id) DO UPDATE SET
            thread_id = excluded.thread_id,
            publication_id = excluded.publication_id,
            author_name = excluded.author_name,
            author_channel_id = excluded.author_channel_id,
            author_avatar_url = excluded.author_avatar_url,
            text = excluded.text,
            like_count = excluded.like_count,
            published_at = excluded.published_at,
            source_updated_at = excluded.source_updated_at,
            can_reply = excluded.can_reply,
            total_reply_count = excluded.total_reply_count,
            risk_level = CASE
                WHEN youtube_comments.risk_level = 'reviewed' THEN 'reviewed'
                ELSE excluded.risk_level
            END,
            risk_reason = CASE
                WHEN youtube_comments.risk_level = 'reviewed' THEN youtube_comments.risk_reason
                ELSE excluded.risk_reason
            END,
            auto_reply_priority = excluded.auto_reply_priority,
            auto_reply_reason = excluded.auto_reply_reason,
            status = CASE
                WHEN ? != '' THEN 'replied'
                ELSE youtube_comments.status
            END,
            reply_youtube_id = CASE
                WHEN ? != '' THEN ?
                ELSE youtube_comments.reply_youtube_id
            END,
            reply_text = CASE
                WHEN ? != '' THEN ?
                ELSE youtube_comments.reply_text
            END,
            reply_published_at = CASE
                WHEN ? != '' THEN ?
                ELSE youtube_comments.reply_published_at
            END,
            error = CASE WHEN ? != '' THEN '' ELSE youtube_comments.error END,
            synced_at = excluded.synced_at,
            updated_at = excluded.updated_at
        ''',
        (
            comment["comment_id"],
            comment.get("thread_id", ""),
            publication_id,
            comment.get("parent_id", ""),
            comment.get("author_name", ""),
            comment.get("author_channel_id", ""),
            comment.get("author_avatar_url", ""),
            comment.get("text", ""),
            int(comment.get("like_count") or 0),
            comment.get("published_at", ""),
            comment.get("updated_at", ""),
            int(bool(comment.get("can_reply", True))),
            int(comment.get("total_reply_count") or 0),
            comment.get("risk_level", "low"),
            comment.get("risk_reason", ""),
            int(comment.get("auto_reply_priority") or 0),
            comment.get("auto_reply_reason", ""),
            "replied" if comment.get("existing_reply_id") else "new",
            comment.get("existing_reply_id", ""),
            comment.get("existing_reply_text", ""),
            comment.get("existing_reply_published_at", ""),
            now,
            now,
            now,
            comment.get("existing_reply_id", ""),
            comment.get("existing_reply_id", ""),
            comment.get("existing_reply_id", ""),
            comment.get("existing_reply_id", ""),
            comment.get("existing_reply_text", ""),
            comment.get("existing_reply_id", ""),
            comment.get("existing_reply_published_at", ""),
            comment.get("existing_reply_id", ""),
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM youtube_comments WHERE comment_id = ?", (comment["comment_id"],)
    ).fetchone()
    conn.close()
    return dict(row)


def list_youtube_comments(
    *,
    channel_db_id: int | None = None,
    video_id: int | None = None,
    status: str | None = None,
    search_query: str = "",
    limit: int = 200,
) -> list[dict]:
    filters = ["videos.video_status = ?"]
    params: list = [VIDEO_STATUS_ACTIVE]
    if channel_db_id is not None:
        filters.append("publications.youtube_channel_id = ?")
        params.append(channel_db_id)
    if video_id is not None:
        filters.append("publications.video_id = ?")
        params.append(video_id)
    if status:
        filters.append("comments.status = ?")
        params.append(status)
    normalized_query = normalize_search_text(search_query)
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    requested_limit = max(1, min(int(limit), 500))
    params.append(500 if normalized_query else requested_limit)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        f'''
        SELECT comments.*, publications.video_id, publications.youtube_channel_id,
               publications.youtube_video_id, publications.published_url,
               channels.title AS channel_title, videos.chat_url,
               videos.prompt_version, videos.video_status,
               COALESCE(NULLIF(videos.generated_title, ''), videos.title) AS video_title
        FROM youtube_comments AS comments
        JOIN video_publications AS publications ON publications.id = comments.publication_id
        JOIN youtube_channels AS channels ON channels.id = publications.youtube_channel_id
        JOIN videos ON videos.id = publications.video_id
        {where}
        ORDER BY comments.published_at DESC, comments.created_at DESC
        LIMIT ?
        ''',
        params,
    ).fetchall()
    conn.close()
    items = [dict(row) for row in rows]
    if normalized_query:
        items = [
            item
            for item in items
            if normalized_query
            in normalize_search_text(
                " ".join(
                    str(item.get(field) or "")
                    for field in (
                        "text",
                        "author_name",
                        "video_title",
                        "published_url",
                    )
                )
            )
        ]
    return items[:requested_limit]


def get_youtube_comments(comment_ids: list[str]) -> list[dict]:
    if not comment_ids:
        return []
    placeholders = ",".join("?" for _ in comment_ids)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        f'''
        SELECT comments.*, publications.video_id, publications.youtube_channel_id,
               publications.youtube_video_id, publications.published_url,
               channels.title AS channel_title, channels.reply_instruction,
               channels.auto_mode, channels.daily_reply_limit,
               channels.reply_interval_minutes,
               channels.quarter_hour_reply_limit, channels.hourly_reply_limit,
               channels.video_half_hour_reply_limit,
               channels.backlog_daily_reply_limit,
               channels.reply_window_start, channels.reply_window_end,
               channels.reply_paused,
               videos.chat_url, videos.prompt_version,
               videos.video_status,
               COALESCE(NULLIF(videos.generated_title, ''), videos.title) AS video_title
        FROM youtube_comments AS comments
        JOIN video_publications AS publications ON publications.id = comments.publication_id
        JOIN youtube_channels AS channels ON channels.id = publications.youtube_channel_id
        JOIN videos ON videos.id = publications.video_id
        WHERE comments.comment_id IN ({placeholders})
          AND videos.video_status = ?
        ''',
        (*comment_ids, VIDEO_STATUS_ACTIVE),
    ).fetchall()
    conn.close()
    rows_by_id = {row["comment_id"]: dict(row) for row in rows}
    return [rows_by_id[comment_id] for comment_id in comment_ids if comment_id in rows_by_id]


def update_youtube_comment(comment_id: str, **changes) -> dict | None:
    allowed = {
        "status",
        "draft_reply",
        "reply_youtube_id",
        "reply_text",
        "error",
        "risk_level",
        "risk_reason",
        "reply_published_at",
        "auto_reply_priority",
        "auto_reply_reason",
        "is_hearted",
    }
    invalid = set(changes) - allowed
    if invalid:
        raise ValueError(f"Unsupported YouTube comment fields: {sorted(invalid)}")
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"UPDATE youtube_comments SET {assignments} WHERE comment_id = ?",
        (*changes.values(), comment_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM youtube_comments WHERE comment_id = ?", (comment_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def count_channel_replies_since(channel_db_id: int, since_iso: str) -> int:
    conn = sqlite3.connect(str(DB_PATH))
    row = conn.execute(
        '''
        SELECT COUNT(*)
        FROM youtube_comments AS comments
        JOIN video_publications AS publications
          ON publications.id = comments.publication_id
        WHERE publications.youtube_channel_id = ?
          AND comments.status = 'replied'
          AND comments.updated_at >= ?
        ''',
        (channel_db_id, since_iso),
    ).fetchone()
    conn.close()
    return int(row[0] if row else 0)


def list_channel_reply_activity(channel_db_id: int, since_iso: str) -> list[dict]:
    """Return actual YouTube reply activity used by the publish scheduler."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        '''
        SELECT publications.video_id, comments.published_at AS comment_published_at,
               COALESCE(NULLIF(comments.reply_published_at, ''), comments.updated_at)
                   AS replied_at
        FROM youtube_comments AS comments
        JOIN video_publications AS publications
          ON publications.id = comments.publication_id
        WHERE publications.youtube_channel_id = ?
          AND comments.status = 'replied'
          AND COALESCE(NULLIF(comments.reply_published_at, ''), comments.updated_at) >= ?
        ORDER BY replied_at DESC
        ''',
        (channel_db_id, since_iso),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def list_recent_channel_reply_texts(channel_db_id: int, limit: int = 20) -> list[str]:
    conn = sqlite3.connect(str(DB_PATH))
    rows = conn.execute(
        '''
        SELECT comments.reply_text
        FROM youtube_comments AS comments
        JOIN video_publications AS publications
          ON publications.id = comments.publication_id
        WHERE publications.youtube_channel_id = ?
          AND comments.status = 'replied'
          AND TRIM(comments.reply_text) != ''
        ORDER BY COALESCE(NULLIF(comments.reply_published_at, ''), comments.updated_at) DESC
        LIMIT ?
        ''',
        (channel_db_id, max(1, min(int(limit), 50))),
    ).fetchall()
    conn.close()
    return [str(row[0]) for row in rows]


def is_managed_media_filename_referenced(filename: str) -> bool:
    normalized_filename = Path(filename).name
    if not normalized_filename or normalized_filename != filename:
        return False
    pattern = f"%{normalized_filename}%"
    conn = sqlite3.connect(str(DB_PATH))
    try:
        row = conn.execute(
            '''
            SELECT EXISTS (
                SELECT 1 FROM videos WHERE generated_script LIKE ?
                UNION ALL
                SELECT 1 FROM audio_tasks
                WHERE audio_url LIKE ? OR segments_json LIKE ?
                UNION ALL
                SELECT 1 FROM system_jobs
                WHERE payload_json LIKE ? OR result_json LIKE ?
            )
            ''',
            (pattern, pattern, pattern, pattern, pattern),
        ).fetchone()
        return bool(row and row[0])
    finally:
        conn.close()

def update_script(video_id: int, new_script: str) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute('SELECT url, title FROM videos WHERE id = ?', (video_id,))
    row = c.fetchone()
    if row is None:
        conn.close()
        return False
    generated_title = extract_generated_video_title(new_script)
    c.execute(
        'UPDATE videos SET generated_script = ?, generated_title = ?, '
        'search_text = ? '
        'WHERE id = ?',
        (
            new_script,
            generated_title,
            build_video_search_text(row[0], row[1], new_script, generated_title),
            video_id,
        ),
    )
    success = c.rowcount > 0
    conn.commit()
    conn.close()
    return success


def update_video_generation(
    video_id: int,
    generated_script: str,
    chat_url: str,
) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute('SELECT url, title FROM videos WHERE id = ?', (video_id,))
    row = c.fetchone()
    if row is None:
        conn.close()
        return False
    generated_title = extract_generated_video_title(generated_script)
    c.execute(
        '''
        UPDATE videos
        SET generated_script = ?, chat_url = ?, generated_title = ?,
            search_text = ?
        WHERE id = ?
        ''',
        (
            generated_script,
            chat_url,
            generated_title,
            build_video_search_text(
                row[0],
                row[1],
                generated_script,
                generated_title,
            ),
            video_id,
        ),
    )
    success = c.rowcount > 0
    conn.commit()
    conn.close()
    return success


def update_video_production_snapshot(video_id: int, snapshot: dict) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    cursor = conn.execute(
        "UPDATE videos SET production_snapshot_json = ? WHERE id = ?",
        (json.dumps(snapshot or {}, ensure_ascii=False), video_id),
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def update_audio_duration(video_id: int, duration_seconds: float | None) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute(
        'UPDATE videos SET audio_duration_seconds = ? WHERE id = ?',
        (duration_seconds, video_id),
    )
    success = c.rowcount > 0
    conn.commit()
    conn.close()
    return success


def update_video_voice(
    video_id: int,
    voice_id: str,
    voice_name: str,
    tts_provider_id: str = "genmax",
    voice_revision: int = 1,
    voice_snapshot_json: str = "{}",
) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute(
        '''
        UPDATE videos
        SET voice_id = ?, voice_name = ?, tts_provider_id = ?,
            voice_revision = ?, voice_snapshot_json = ?
        WHERE id = ?
        ''',
        (
            voice_id,
            voice_name,
            tts_provider_id,
            max(1, int(voice_revision or 1)),
            voice_snapshot_json or "{}",
            video_id,
        ),
    )
    success = c.rowcount > 0
    conn.commit()
    conn.close()
    return success

def get_audio_task(video_id: int) -> dict:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute('SELECT * FROM audio_tasks WHERE video_id = ?', (video_id,))
    row = c.fetchone()
    conn.close()
    return dict(row) if row else None


def get_audio_review(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute('SELECT * FROM audio_reviews WHERE video_id = ?', (video_id,))
    row = c.fetchone()
    conn.close()
    if row is None:
        return None
    review = dict(row)
    try:
        review["report"] = json.loads(review.get("report_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        review["report"] = {}
    review.pop("report_json", None)
    return review


def upsert_audio_review(
    video_id: int,
    script_hash: str,
    status: str,
    report: dict,
    reviewed_at: str = "",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute(
        '''
        INSERT INTO audio_reviews (
            video_id, script_hash, status, report_json, reviewed_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO UPDATE SET
            script_hash = excluded.script_hash,
            status = excluded.status,
            report_json = excluded.report_json,
            reviewed_at = excluded.reviewed_at,
            updated_at = excluded.updated_at
        ''',
        (
            video_id,
            script_hash,
            status,
            json.dumps(report, ensure_ascii=False),
            reviewed_at,
            now,
        ),
    )
    conn.commit()
    conn.close()
    return get_audio_review(video_id)


def list_audio_reviews(limit: int | None = 100) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    limit_clause = " LIMIT ?" if limit is not None else ""
    params: list = [VIDEO_STATUS_ACTIVE]
    if limit is not None:
        params.append(max(1, min(int(limit), 500)))
    c.execute(
        f'''
        SELECT audio_reviews.*,
               COALESCE(NULLIF(videos.generated_title, ''), videos.title) AS title,
               videos.title AS original_title,
               videos.generated_title AS generated_title,
               videos.url AS video_url
        FROM audio_reviews
        JOIN videos ON videos.id = audio_reviews.video_id
        WHERE videos.video_status = ?
        ORDER BY audio_reviews.updated_at DESC
        {limit_clause}
        ''',
        params,
    )
    rows = c.fetchall()
    conn.close()
    reviews = []
    for row in rows:
        review = dict(row)
        try:
            review["report"] = json.loads(review.get("report_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            review["report"] = {}
        review.pop("report_json", None)
        reviews.append(review)
    return reviews


def _decode_script_body_revision(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    revision = dict(row)
    try:
        revision["report"] = json.loads(revision.get("report_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        revision["report"] = {}
    revision.pop("report_json", None)
    return revision


def create_script_body_revision(
    *,
    video_id: int,
    job_id: str,
    base_script_hash: str,
    original_body: str,
    prompt_version: str,
    scope: str = "body",
    original_narration: str = "",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute(
            '''
            INSERT INTO script_body_revisions (
                video_id, job_id, base_script_hash, scope, original_body,
                original_narration, candidate_body, candidate_body_hash,
                candidate_narration, candidate_narration_hash, status, report_json,
                chat_url, prompt_version, created_at, updated_at, applied_at
            ) VALUES (?, ?, ?, ?, ?, ?, '', '', '', '', 'queued', '{}', '', ?, ?, ?, '')
            ''',
            (
                int(video_id),
                str(job_id or ""),
                str(base_script_hash or ""),
                str(scope or "body"),
                str(original_body or ""),
                str(original_narration or ""),
                str(prompt_version or ""),
                now,
                now,
            ),
        )
        revision_id = int(cursor.lastrowid)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM script_body_revisions WHERE id = ?",
            (revision_id,),
        ).fetchone()
        return _decode_script_body_revision(row) or {}
    finally:
        conn.close()


SCRIPT_BODY_REVISION_MUTABLE_FIELDS = {
    "candidate_body",
    "candidate_body_hash",
    "candidate_narration",
    "candidate_narration_hash",
    "status",
    "report_json",
    "chat_url",
    "job_id",
    "applied_at",
}


def update_script_body_revision(revision_id: int, **changes) -> dict | None:
    invalid = set(changes) - SCRIPT_BODY_REVISION_MUTABLE_FIELDS
    if invalid:
        raise ValueError(f"Unsupported script body revision fields: {sorted(invalid)}")
    if not changes:
        return get_script_body_revision(revision_id)
    encoded = dict(changes)
    if "report_json" in encoded and not isinstance(encoded["report_json"], str):
        encoded["report_json"] = json.dumps(encoded["report_json"], ensure_ascii=False)
    encoded["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in encoded)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    try:
        conn.execute(
            f"UPDATE script_body_revisions SET {assignments} WHERE id = ?",
            (*encoded.values(), int(revision_id)),
        )
        conn.commit()
    finally:
        conn.close()
    return get_script_body_revision(revision_id)


def get_script_body_revision(revision_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM script_body_revisions WHERE id = ?",
            (int(revision_id),),
        ).fetchone()
        return _decode_script_body_revision(row)
    finally:
        conn.close()


def get_script_body_revision_by_job_id(job_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM script_body_revisions WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (str(job_id or ""),),
        ).fetchone()
        return _decode_script_body_revision(row)
    finally:
        conn.close()


def delete_script_body_revision(revision_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    try:
        cursor = conn.execute(
            "DELETE FROM script_body_revisions WHERE id = ?",
            (int(revision_id),),
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def get_latest_script_body_revision(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            '''
            SELECT * FROM script_body_revisions
            WHERE video_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            ''',
            (int(video_id),),
        ).fetchone()
        return _decode_script_body_revision(row)
    finally:
        conn.close()


def apply_script_body_revision(
    revision_id: int,
    *,
    expected_script: str,
    new_script: str,
) -> dict | None:
    """Apply one draft only when the video script still equals its base snapshot."""

    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        revision = conn.execute(
            "SELECT * FROM script_body_revisions WHERE id = ?",
            (int(revision_id),),
        ).fetchone()
        if revision is None:
            conn.execute("ROLLBACK")
            return None
        if revision["status"] not in {"draft", "needs_review"}:
            raise ValueError("Revision kịch bản không còn ở trạng thái có thể áp dụng.")

        video = conn.execute(
            "SELECT url, title, generated_script FROM videos WHERE id = ?",
            (int(revision["video_id"]),),
        ).fetchone()
        if video is None:
            raise ValueError("Video của revision không còn tồn tại.")
        if str(video["generated_script"] or "") != str(expected_script or ""):
            raise ValueError("Kịch bản đã thay đổi sau khi tạo revision; không ghi đè tự động.")

        generated_title = extract_generated_video_title(new_script)
        cursor = conn.execute(
            '''
            UPDATE videos
            SET generated_script = ?, generated_title = ?, search_text = ?
            WHERE id = ? AND generated_script = ?
            ''',
            (
                new_script,
                generated_title,
                build_video_search_text(
                    video["url"],
                    video["title"],
                    new_script,
                    generated_title,
                ),
                int(revision["video_id"]),
                expected_script,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("Kịch bản đã thay đổi đồng thời; không ghi đè tự động.")

        now = utc_now()
        conn.execute(
            '''
            UPDATE script_body_revisions
            SET status = 'applied', applied_at = ?, updated_at = ?
            WHERE id = ?
            ''',
            (now, now, int(revision_id)),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return get_script_body_revision(revision_id)


def get_metadata_review(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute('SELECT * FROM metadata_reviews WHERE video_id = ?', (video_id,))
    row = c.fetchone()
    conn.close()
    if row is None:
        return None
    review = dict(row)
    try:
        review["report"] = json.loads(review.get("report_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        review["report"] = {}
    review.pop("report_json", None)
    return review


def upsert_metadata_review(
    video_id: int,
    script_hash: str,
    metadata_hash: str,
    status: str,
    report: dict,
    reviewed_at: str = "",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute(
        '''
        INSERT INTO metadata_reviews (
            video_id, script_hash, metadata_hash, status, report_json,
            reviewed_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO UPDATE SET
            script_hash = excluded.script_hash,
            metadata_hash = excluded.metadata_hash,
            status = excluded.status,
            report_json = excluded.report_json,
            reviewed_at = excluded.reviewed_at,
            updated_at = excluded.updated_at
        ''',
        (
            video_id,
            script_hash,
            metadata_hash,
            status,
            json.dumps(report, ensure_ascii=False),
            reviewed_at,
            now,
        ),
    )
    conn.commit()
    conn.close()
    return get_metadata_review(video_id)

def get_audio_task_by_request_hash(request_hash: str) -> dict:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute(
        '''
        SELECT audio_tasks.* FROM audio_tasks
        JOIN videos ON videos.id = audio_tasks.video_id
        WHERE audio_tasks.request_hash = ? AND videos.video_status = ?
        ORDER BY
            CASE audio_tasks.status
                WHEN 'completed' THEN 0
                WHEN 'processing' THEN 1
                WHEN 'queued' THEN 2
                WHEN 'pending' THEN 3
                WHEN 'failed' THEN 4
                ELSE 5
            END,
            created_at ASC
        LIMIT 1
        ''',
        (request_hash, VIDEO_STATUS_ACTIVE),
    )
    row = c.fetchone()
    conn.close()
    return dict(row) if row else None

def get_active_audio_tasks() -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute(
        '''
        SELECT audio_tasks.*
        FROM audio_tasks
        JOIN videos ON videos.id = audio_tasks.video_id
        WHERE audio_tasks.status IN ('pending', 'processing', 'queued')
          AND videos.video_status = ?
        ''',
        (VIDEO_STATUS_ACTIVE,),
    )
    rows = c.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def list_audio_tasks(limit: int | None = 100) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    limit_clause = " LIMIT ?" if limit is not None else ""
    params: list = [VIDEO_STATUS_ACTIVE]
    if limit is not None:
        params.append(max(1, min(int(limit), 500)))
    c.execute(
        f'''
        SELECT audio_tasks.*,
               COALESCE(NULLIF(videos.generated_title, ''), videos.title) AS title,
               videos.title AS original_title,
               videos.generated_title AS generated_title,
               videos.url AS video_url
        FROM audio_tasks
        JOIN videos ON videos.id = audio_tasks.video_id
        WHERE videos.video_status = ?
        ORDER BY audio_tasks.updated_at DESC
        {limit_clause}
        ''',
        params,
    )
    rows = c.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def upsert_audio_task(
    video_id: int,
    request_hash: str,
    task_id: str,
    status: str,
    audio_url: str = '',
    error: str = '',
    segments_json: str = '',
    voice_id: str = '',
    voice_name: str = '',
    tts_provider_id: str = 'genmax',
    voice_revision: int = 1,
    voice_snapshot_json: str = '{}',
) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute(
        '''
        INSERT INTO audio_tasks (
            video_id, request_hash, task_id, status, audio_url, error,
            segments_json, voice_id, voice_name, tts_provider_id,
            voice_revision, voice_snapshot_json, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO UPDATE SET
            request_hash = excluded.request_hash,
            task_id = excluded.task_id,
            status = excluded.status,
            audio_url = excluded.audio_url,
            error = excluded.error,
            segments_json = excluded.segments_json,
            voice_id = CASE
                WHEN excluded.voice_id != '' THEN excluded.voice_id
                ELSE audio_tasks.voice_id
            END,
            voice_name = CASE
                WHEN excluded.voice_name != '' THEN excluded.voice_name
                ELSE audio_tasks.voice_name
            END,
            tts_provider_id = CASE
                WHEN excluded.tts_provider_id != '' THEN excluded.tts_provider_id
                ELSE audio_tasks.tts_provider_id
            END,
            voice_revision = excluded.voice_revision,
            voice_snapshot_json = CASE
                WHEN excluded.voice_snapshot_json NOT IN ('', '{}')
                THEN excluded.voice_snapshot_json
                ELSE audio_tasks.voice_snapshot_json
            END,
            updated_at = excluded.updated_at
        WHERE NOT (
            audio_tasks.status = 'completed'
            AND audio_tasks.request_hash = excluded.request_hash
            AND excluded.status != 'completed'
        )
        ''',
        (
            video_id,
            request_hash,
            task_id,
            status,
            audio_url,
            error,
            segments_json,
            voice_id,
            voice_name,
            tts_provider_id,
            max(1, int(voice_revision or 1)),
            voice_snapshot_json or '{}',
            now,
            now,
        ),
    )
    conn.commit()
    conn.close()
    return get_audio_task(video_id)


TTS_PREVIEW_MUTABLE_FIELDS = {
    "status",
    "audio_filename",
    "duration_seconds",
    "error",
}


def _decode_tts_preview(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    preview = dict(row)
    try:
        preview["voice_snapshot"] = json.loads(
            preview.get("voice_snapshot_json") or "{}"
        )
    except (TypeError, json.JSONDecodeError):
        preview["voice_snapshot"] = {}
    preview.pop("voice_snapshot_json", None)
    return preview


def create_tts_preview(
    *,
    preview_id: str,
    provider_task_id: str,
    request_hash: str,
    status: str,
    text: str,
    voice_id: str,
    voice_name: str,
    tts_provider_id: str,
    voice_revision: int,
    voice_snapshot_json: str,
    expires_at: str,
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        '''
        INSERT INTO tts_previews (
            id, provider_task_id, request_hash, status, text,
            character_count, voice_id, voice_name, tts_provider_id,
            voice_revision, voice_snapshot_json, created_at, updated_at,
            expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            preview_id,
            provider_task_id,
            request_hash,
            status,
            text,
            len(text),
            voice_id,
            voice_name,
            tts_provider_id,
            max(1, int(voice_revision or 1)),
            voice_snapshot_json or "{}",
            now,
            now,
            expires_at,
        ),
    )
    conn.commit()
    conn.close()
    return get_tts_preview(preview_id)


def get_tts_preview(preview_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM tts_previews WHERE id = ?",
        (preview_id,),
    ).fetchone()
    conn.close()
    return _decode_tts_preview(row)


def list_active_tts_previews(provider_id: str = "") -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    filters = ["status IN ('queued', 'processing')", "expires_at > ?"]
    params: list = [utc_now()]
    if provider_id:
        filters.append("tts_provider_id = ?")
        params.append(provider_id)
    rows = conn.execute(
        f"SELECT * FROM tts_previews WHERE {' AND '.join(filters)} "
        "ORDER BY created_at ASC",
        params,
    ).fetchall()
    conn.close()
    return [_decode_tts_preview(row) for row in rows]


def update_tts_preview(preview_id: str, **changes) -> dict | None:
    invalid_fields = set(changes) - TTS_PREVIEW_MUTABLE_FIELDS
    if invalid_fields:
        raise ValueError(f"Unsupported TTS preview fields: {sorted(invalid_fields)}")
    if not changes:
        return get_tts_preview(preview_id)
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        f"UPDATE tts_previews SET {assignments} WHERE id = ?",
        (*changes.values(), preview_id),
    )
    conn.commit()
    conn.close()
    return get_tts_preview(preview_id)


def delete_expired_tts_previews(now: str | None = None) -> list[dict]:
    cutoff = now or utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM tts_previews WHERE expires_at <= ?",
            (cutoff,),
        ).fetchall()
        conn.execute(
            "DELETE FROM tts_previews WHERE expires_at <= ?",
            (cutoff,),
        )
        conn.execute("COMMIT")
        return [_decode_tts_preview(row) for row in rows]
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


SHORT_VIDEO_AUDIO_PREVIEW_MUTABLE_FIELDS = {
    "status",
    "audio_filename",
    "duration_seconds",
    "error",
    "expires_at",
}


def _decode_short_video_audio_preview(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def get_short_video_audio_preview(preview_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM short_video_audio_previews WHERE id = ?",
        (str(preview_id),),
    ).fetchone()
    conn.close()
    return _decode_short_video_audio_preview(row)


def get_short_video_audio_preview_by_job(job_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM short_video_audio_previews WHERE job_id = ?",
        (str(job_id),),
    ).fetchone()
    conn.close()
    return _decode_short_video_audio_preview(row)


def update_short_video_audio_preview(preview_id: str, **changes) -> dict | None:
    invalid_fields = set(changes) - SHORT_VIDEO_AUDIO_PREVIEW_MUTABLE_FIELDS
    if invalid_fields:
        raise ValueError(
            f"Unsupported Short Video audio preview fields: {sorted(invalid_fields)}"
        )
    if not changes:
        return get_short_video_audio_preview(preview_id)
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        f"UPDATE short_video_audio_previews SET {assignments} WHERE id = ?",
        (*changes.values(), str(preview_id)),
    )
    conn.commit()
    conn.close()
    return get_short_video_audio_preview(preview_id)


def create_short_video_audio_preview_with_job(
    *,
    preview_id: str,
    project_key: str,
    profile_id: str,
    request_hash: str,
    poem_excerpt: str,
    job_id: str,
    payload: dict,
    expires_at: str,
    voice_snapshot: dict,
) -> tuple[dict, dict, bool]:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM short_video_audio_previews WHERE expires_at <= ?",
            (now,),
        )
        existing = conn.execute(
            "SELECT * FROM short_video_audio_previews WHERE request_hash = ?",
            (str(request_hash),),
        ).fetchone()
        if existing is not None:
            job = conn.execute(
                "SELECT * FROM system_jobs WHERE id = ?",
                (str(existing["job_id"]),),
            ).fetchone()
            conn.execute("COMMIT")
            return (
                _decode_short_video_audio_preview(existing),
                _decode_system_job(job) or {},
                False,
            )
        voice_id = str(voice_snapshot.get("voice_id") or profile_id)
        voice_name = str(voice_snapshot.get("voice_name") or profile_id)
        provider_id = str(voice_snapshot.get("provider_id") or "vieneu_v3_turbo")
        voice_revision = max(1, int(voice_snapshot.get("voice_revision") or 1))
        voice_snapshot_json = json.dumps(voice_snapshot, ensure_ascii=False)
        conn.execute(
            '''
            INSERT INTO short_video_audio_previews (
                id, project_key, profile_id, request_hash, status,
                poem_excerpt, job_id, audio_filename, duration_seconds,
                error, created_at, updated_at, expires_at
            ) VALUES (?, ?, ?, ?, 'queued', ?, ?, '', NULL, '', ?, ?, ?)
            ''',
            (
                str(preview_id),
                str(project_key),
                str(profile_id),
                str(request_hash),
                str(poem_excerpt),
                str(job_id),
                now,
                now,
                str(expires_at),
            ),
        )
        conn.execute(
            '''
            INSERT INTO system_jobs (
                id, job_type, status, title, progress, payload_json,
                result_json, error, prompt_version, voice_id, voice_name,
                tts_provider_id, voice_revision, voice_snapshot_json,
                created_at, updated_at
            ) VALUES (?, 'short_video_audio_preview', 'queued', ?,
                'Đang chờ tạo bản nghe thử', ?, '{}', '', ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                str(job_id),
                f"Nghe thử giọng ngâm: {project_key}",
                json.dumps(payload, ensure_ascii=False),
                str((payload.get("audio_profile") or {}).get("profile_version") or "1"),
                voice_id,
                voice_name,
                provider_id,
                voice_revision,
                voice_snapshot_json,
                now,
                now,
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return (
        get_short_video_audio_preview(preview_id) or {},
        get_system_job(job_id) or {},
        True,
    )


SYSTEM_JOB_JSON_FIELDS = {"payload_json", "result_json"}
SYSTEM_JOB_MUTABLE_FIELDS = {
    "status",
    "title",
    "progress",
    "payload_json",
    "result_json",
    "error",
    "video_id",
    "prompt_version",
    "voice_id",
    "voice_name",
    "tts_provider_id",
    "voice_revision",
    "voice_snapshot_json",
    "attempt",
    "recovery_count",
    "resume_from_step",
    "next_retry_at",
    "cancel_requested",
    "started_at",
    "finished_at",
}


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _publication_zone(timezone_name: str) -> ZoneInfo:
    clean_name = str(timezone_name or "").strip()
    if not clean_name:
        raise ValueError("Timezone IANA không được để trống")
    try:
        return ZoneInfo(clean_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Timezone IANA không hợp lệ: {clean_name}") from exc


def _local_slot_epoch(
    target_date: datetime.date,
    slot_time: datetime.time,
    zone: ZoneInfo,
) -> int | None:
    """Return the epoch for a local wall-clock slot, or None for a DST gap."""
    naive_value = datetime.datetime.combine(target_date, slot_time)
    zoned_value = naive_value.replace(tzinfo=zone)
    epoch = int(zoned_value.timestamp())
    round_trip = datetime.datetime.fromtimestamp(epoch, zone).replace(tzinfo=None)
    if round_trip != naive_value:
        return None
    return epoch


def _decode_system_job(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    job = dict(row)
    for field in SYSTEM_JOB_JSON_FIELDS:
        try:
            job[field.removesuffix("_json")] = json.loads(job.get(field) or "{}")
        except (TypeError, json.JSONDecodeError):
            job[field.removesuffix("_json")] = {}
        job.pop(field, None)
    job["cancel_requested"] = bool(job.get("cancel_requested"))
    return job


def _fast_system_job(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    job = dict(row)
    job["payload"] = {}
    job["result"] = {}
    for field in SYSTEM_JOB_JSON_FIELDS:
        job.pop(field, None)
    job["cancel_requested"] = bool(job.get("cancel_requested"))
    return job


def get_system_jobs_payload_and_result(job_ids: list[str]) -> dict[str, tuple[dict, dict]]:
    if not job_ids:
        return {}
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    placeholders = ", ".join("?" for _ in job_ids)
    rows = conn.execute(
        f"SELECT id, payload_json, result_json FROM system_jobs WHERE id IN ({placeholders})",
        job_ids,
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        jid = r["id"]
        try:
            p = json.loads(r["payload_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            p = {}
        try:
            res = json.loads(r["result_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            res = {}
        result[jid] = (p, res)
    return result


def create_system_job(
    job_id: str,
    job_type: str,
    title: str,
    payload: dict,
    prompt_version: str = "",
    voice_id: str = "",
    voice_name: str = "",
    tts_provider_id: str = "genmax",
    voice_revision: int = 1,
    voice_snapshot_json: str = "{}",
    status: str = "queued",
    video_id: int | None = None,
) -> dict:
    now = utc_now()
    initial_progress = "Đang chạy" if status == "running" else "Đang chờ trong hàng đợi"
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    c = conn.cursor()
    c.execute(
        '''
        INSERT INTO system_jobs (
            id, job_type, status, title, progress, payload_json,
            result_json, error, video_id, prompt_version, voice_id, voice_name,
            tts_provider_id, voice_revision, voice_snapshot_json,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, '{}', '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            job_id,
            job_type,
            status,
            title,
            initial_progress,
            json.dumps(payload, ensure_ascii=False),
            video_id,
            prompt_version,
            voice_id,
            voice_name,
            tts_provider_id,
            max(1, int(voice_revision or 1)),
            voice_snapshot_json or "{}",
            now,
            now,
        ),
    )
    conn.commit()
    conn.close()
    return get_system_job(job_id)


def create_system_job_if_absent(
    *,
    job_id: str,
    job_type: str,
    title: str,
    payload: dict,
    video_id: int,
    prompt_version: str = "",
    dedupe_job_types: tuple[str, ...] | None = None,
) -> tuple[dict, bool]:
    """Atomically return an active video job or create the requested one."""
    job_types = tuple(dedupe_job_types or (job_type,))
    if not job_types:
        job_types = (job_type,)
    placeholders = ", ".join("?" for _ in job_types)
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            f'''
            SELECT * FROM system_jobs
            WHERE video_id = ?
              AND job_type IN ({placeholders})
              AND status IN ('queued', 'running', 'retry_wait', 'paused')
              AND cancel_requested = 0
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            ''',
            (video_id, *job_types),
        ).fetchone()
        if existing is not None:
            conn.execute("COMMIT")
            return _decode_system_job(existing), False

        conn.execute(
            '''
            INSERT INTO system_jobs (
                id, job_type, status, title, progress, payload_json,
                result_json, error, video_id, prompt_version,
                created_at, updated_at
            ) VALUES (?, ?, 'queued', ?, 'Đang chờ trong hàng đợi', ?, '{}', '', ?, ?, ?, ?)
            ''',
            (
                job_id,
                job_type,
                title,
                json.dumps(payload, ensure_ascii=False),
                video_id,
                prompt_version,
                now,
                now,
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    created = get_system_job(job_id)
    if created is None:
        raise RuntimeError("Không thể đọc lại system job vừa tạo.")
    return created, True


def reclassify_active_system_job(
    job_id: str,
    *,
    expected_job_type: str,
    new_job_type: str,
    title: str,
    progress: str,
) -> dict | None:
    """Move one non-terminal job to another durable queue without changing its id."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT job_type, status FROM system_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if (
            row is None
            or row["job_type"] != expected_job_type
            or row["status"] not in {"queued", "running", "retry_wait", "paused"}
        ):
            conn.execute("COMMIT")
            return get_system_job(job_id) if row is not None else None
        conn.execute(
            '''
            UPDATE system_jobs
            SET job_type = ?, title = ?, progress = ?, updated_at = ?
            WHERE id = ?
            ''',
            (new_job_type, title, progress, utc_now(), job_id),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return get_system_job(job_id)


def get_system_job(job_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM system_jobs WHERE id = ?", (job_id,))
    row = c.fetchone()
    conn.close()
    return _decode_system_job(row)


def list_system_jobs(
    limit: int | None = 100,
    job_type: str | None = None,
    video_id: int | None = None,
    statuses: list[str] | set[str] | tuple[str, ...] | None = None,
    offset: int = 0,
    include_json: bool = True,
) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    filters = [
        "(system_jobs.video_id IS NULL OR videos.video_status = ?)"
    ]
    params: list = [VIDEO_STATUS_ACTIVE]
    if job_type:
        filters.append("system_jobs.job_type = ?")
        params.append(job_type)
    if video_id is not None:
        filters.append("system_jobs.video_id = ?")
        params.append(video_id)
    if statuses:
        status_list = list(statuses)
        placeholders = ", ".join("?" for _ in status_list)
        filters.append(f"system_jobs.status IN ({placeholders})")
        params.extend(status_list)
    where_clause = f" WHERE {' AND '.join(filters)}"
    limit_clause = ""
    if limit is not None:
        limit_val = max(1, min(int(limit), 500))
        if offset > 0:
            limit_clause = " LIMIT ? OFFSET ?"
            params.extend([limit_val, max(0, int(offset))])
        else:
            limit_clause = " LIMIT ?"
            params.append(limit_val)
    if include_json:
        select_fields = "system_jobs.*"
    else:
        select_fields = (
            "system_jobs.id, system_jobs.job_type, system_jobs.status, system_jobs.title, "
            "system_jobs.progress, system_jobs.error, system_jobs.video_id, system_jobs.prompt_version, "
            "system_jobs.voice_id, system_jobs.voice_name, system_jobs.tts_provider_id, "
            "system_jobs.voice_revision, system_jobs.attempt, system_jobs.recovery_count, "
            "system_jobs.resume_from_step, system_jobs.next_retry_at, system_jobs.cancel_requested, "
            "system_jobs.created_at, system_jobs.updated_at, system_jobs.started_at, system_jobs.finished_at"
        )
    c.execute(
        f'''
        SELECT {select_fields},
               videos.url AS video_url,
               videos.title AS original_title,
               videos.generated_title AS generated_title
        FROM system_jobs
        LEFT JOIN videos ON videos.id = system_jobs.video_id
        {where_clause}
        ORDER BY system_jobs.created_at DESC
        {limit_clause}
        ''',
        params,
    )
    rows = c.fetchall()
    conn.close()
    if not include_json:
        return [_fast_system_job(row) for row in rows]
    return [_decode_system_job(row) for row in rows]


def get_system_jobs_summary_counts(
    job_type: str | None = None,
) -> dict[str, int]:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    c = conn.cursor()
    sys_filters = ["(system_jobs.video_id IS NULL OR videos.video_status = ?)"]
    sys_params: list = [VIDEO_STATUS_ACTIVE]
    normalized_type = str(job_type or "").strip()
    if normalized_type == "all":
        normalized_type = ""

    include_system = False
    include_audio = False
    include_audio_review = False

    if normalized_type == "youtube_publish":
        sys_filters.append("system_jobs.job_type IN ('youtube_publish', 'youtube_upload')")
        include_system = True
    elif normalized_type in {
        "video_generation", "fb_crosspost", "fb_crosspost_sync",
        "flow_media_generation", "muse_media_generation", "video_render",
        "video_qc", "visual_scene_plan", "competitor_scan", "comment_sync",
        "comment_draft", "comment_publish", "youtube_pinned_comment",
        "comment_video_import",
        "trust_builder_session", "thumbnail_generation", "tiktok_publish",
    }:
        sys_filters.append("system_jobs.job_type = ?")
        sys_params.append(normalized_type)
        include_system = True
    elif not normalized_type:
        sys_filters.append("system_jobs.job_type != 'vieneu_tts_generation'")
        include_system = True
        include_audio = True
        include_audio_review = True
    elif normalized_type == "audio":
        include_audio = True
    elif normalized_type == "audio_review":
        include_audio_review = True

    total = 0
    active = 0
    error = 0

    if include_system:
        where_clause = f" WHERE {' AND '.join(sys_filters)}"
        c.execute(
            f'''
            SELECT 
                COUNT(1) AS total,
                SUM(CASE WHEN system_jobs.status IN ('queued', 'running', 'retry_wait', 'paused') THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN system_jobs.status IN ('error', 'failed', 'review_blocked') THEN 1 ELSE 0 END) AS error
            FROM system_jobs
            LEFT JOIN videos ON videos.id = system_jobs.video_id
            {where_clause}
            ''',
            sys_params,
        )
        row = c.fetchone()
        if row:
            total += int(row[0] or 0)
            active += int(row[1] or 0)
            error += int(row[2] or 0)

    if include_audio:
        c.execute(
            '''
            SELECT 
                COUNT(1) AS total,
                SUM(CASE WHEN audio_tasks.status IN ('queued', 'pending', 'processing') THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN audio_tasks.status IN ('failed', 'interrupted') THEN 1 ELSE 0 END) AS error
            FROM audio_tasks
            JOIN videos ON videos.id = audio_tasks.video_id
            WHERE videos.video_status = ?
            ''',
            (VIDEO_STATUS_ACTIVE,),
        )
        row = c.fetchone()
        if row:
            total += int(row[0] or 0)
            active += int(row[1] or 0)
            error += int(row[2] or 0)

    if include_audio_review:
        c.execute(
            '''
            SELECT 
                COUNT(1) AS total,
                SUM(CASE WHEN audio_reviews.status IN ('queued', 'processing') THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN audio_reviews.status IN ('failed', 'rejected', 'blocked') THEN 1 ELSE 0 END) AS error
            FROM audio_reviews
            JOIN videos ON videos.id = audio_reviews.video_id
            WHERE videos.video_status = ?
            ''',
            (VIDEO_STATUS_ACTIVE,),
        )
        row = c.fetchone()
        if row:
            total += int(row[0] or 0)
            active += int(row[1] or 0)
            error += int(row[2] or 0)

    conn.close()
    return {"total": total, "active": active, "error": error}


def list_active_system_jobs(job_type: str | None = None) -> list[dict]:
    """Return every active job in stable ownership order without a UI limit."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    filters = ["status IN ('queued', 'running', 'retry_wait', 'paused')"]
    params: list = []
    if job_type:
        filters.append("job_type = ?")
        params.append(job_type)
    rows = conn.execute(
        f'''
        SELECT * FROM system_jobs
        WHERE {' AND '.join(filters)}
        ORDER BY created_at ASC, id ASC
        ''',
        params,
    ).fetchall()
    conn.close()
    return [_decode_system_job(row) for row in rows]


def pause_queued_attention_jobs() -> int:
    """Keep verification jobs paused and normalize interrupted auto-login state."""
    candidates = list_active_system_jobs()
    paused = 0
    for job in candidates:
        result = dict(job.get("result") or {})
        if (
            job.get("status") == "paused"
            and result.get("automatic_login") == "pending"
        ):
            result["automatic_login"] = "interrupted"
            update_system_job(
                job["id"],
                progress=(
                    "Auto Login tự động bị gián đoạn khi hệ thống khởi động lại; "
                    "cần xác minh thủ công"
                ),
                result_json=result,
            )
            continue
        if not result.get("attention_required"):
            continue
        if job.get("status") not in {"queued", "retry_wait"}:
            continue
        update_system_job(
            job["id"],
            status="paused",
            progress="Cần xác minh phiên ChatGPT trước khi tiếp tục",
            next_retry_at="",
            started_at="",
        )
        paused += 1
    return paused


def fail_interrupted_system_jobs(job_type: str, message: str) -> int:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    now = utc_now()
    try:
        rows = conn.execute(
            "SELECT id, cancel_requested FROM system_jobs WHERE job_type = ? AND status IN ('running', 'queued', 'processing')",
            (job_type,),
        ).fetchall()
        count = len(rows)
        for row in rows:
            new_status = "canceled" if row["cancel_requested"] else "failed"
            conn.execute(
                "UPDATE system_jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                (new_status, message, now, row["id"]),
            )
        conn.commit()
        return count
    finally:
        conn.close()


def has_active_system_job_for_video(job_type: str, video_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH))
    row = conn.execute(
        '''
        SELECT 1 FROM system_jobs
        WHERE job_type = ? AND video_id = ?
          AND status IN ('queued', 'running', 'retry_wait', 'paused')
        LIMIT 1
        ''',
        (job_type, video_id),
    ).fetchone()
    conn.close()
    return row is not None


def update_system_job(job_id: str, **changes) -> dict | None:
    invalid_fields = set(changes) - SYSTEM_JOB_MUTABLE_FIELDS
    if invalid_fields:
        raise ValueError(f"Unsupported system job fields: {sorted(invalid_fields)}")
    if not changes:
        return get_system_job(job_id)

    encoded_changes = dict(changes)
    for field in SYSTEM_JOB_JSON_FIELDS:
        if field in encoded_changes and not isinstance(encoded_changes[field], str):
            encoded_changes[field] = json.dumps(
                encoded_changes[field],
                ensure_ascii=False,
            )
    encoded_changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in encoded_changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    c = conn.cursor()
    c.execute(
        f"UPDATE system_jobs SET {assignments} WHERE id = ?",
        (*encoded_changes.values(), job_id),
    )
    conn.commit()
    conn.close()
    return get_system_job(job_id)


def update_editable_video_job(
    job_id: str,
    *,
    title: str,
    payload: dict,
    prompt_version: str,
    voice_id: str,
    voice_name: str = "",
    tts_provider_id: str = "genmax",
    voice_revision: int = 1,
    voice_snapshot_json: str = "{}",
) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM system_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        if row["job_type"] != "video_generation":
            raise ValueError("Chỉ có thể sửa job tạo video.")
        if row["status"] not in {"queued", "paused", "error", "canceled"}:
            raise ValueError("Không thể sửa job đang chạy hoặc đã hoàn thành.")
        if row["video_id"] is not None and row["status"] in {"queued", "paused"}:
            raise ValueError(
                "Job đã có checkpoint nên không thể sửa khi đang chờ tiếp tục."
            )

        changes = {
            "title": title,
            "payload_json": json.dumps(payload, ensure_ascii=False),
            "prompt_version": prompt_version,
            "voice_id": voice_id,
            "voice_name": voice_name,
            "tts_provider_id": tts_provider_id,
            "voice_revision": max(1, int(voice_revision or 1)),
            "voice_snapshot_json": voice_snapshot_json or "{}",
            "updated_at": utc_now(),
        }
        if row["status"] in {"error", "canceled"}:
            changes.update({
                "progress": "Đã cập nhật; sẵn sàng chạy lại",
                "result_json": "{}",
                "error": "",
                "video_id": None,
                "recovery_count": 0,
                "resume_from_step": "",
                "next_retry_at": "",
                "cancel_requested": 0,
            })
        assignments = ", ".join(f"{field} = ?" for field in changes)
        conn.execute(
            f"UPDATE system_jobs SET {assignments} WHERE id = ?",
            (*changes.values(), job_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return get_system_job(job_id)


def delete_system_job(job_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM system_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        if row["status"] == "running":
            raise ValueError("Hãy dừng job đang chạy trước khi xóa.")
        conn.execute("DELETE FROM system_jobs WHERE id = ?", (job_id,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return _decode_system_job(row)


def purge_stale_competitor_scans(retention_hours: float = 24.0) -> int:
    """Purge finished competitor_scan jobs older than retention threshold to keep system_jobs lean."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    try:
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=max(1.0, float(retention_hours)))
        ).isoformat()
        cursor = conn.execute(
            """
            DELETE FROM system_jobs
            WHERE job_type = 'competitor_scan'
              AND status IN ('completed', 'done', 'canceled')
              AND created_at < ?
            """,
            (cutoff,),
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


SCHEDULED_RETRY_JOB_TYPES = frozenset(
    {
        "comment_publish",
        "youtube_pinned_comment",
        "comment_sync",
        "comment_draft",
        "flow_media_generation",
        "muse_media_generation",
        "full_movie_thumbnail",
    }
)


def claim_next_system_job(job_type: str) -> dict | None:
    from nexus_engine.services import drain_mode
    if drain_mode.is_drain_mode_active():
        return None
    now = utc_now()
    uses_scheduled_retry = int(job_type in SCHEDULED_RETRY_JOB_TYPES)
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            '''
            SELECT * FROM system_jobs
            WHERE job_type = ? AND cancel_requested = 0
              AND status IN ('queued', 'retry_wait')
              AND (
                  ? = 0
                  OR status = 'queued'
                  OR next_retry_at = '' OR next_retry_at <= ?
              )
              AND (
                  video_id IS NULL OR EXISTS (
                      SELECT 1 FROM videos
                      WHERE videos.id = system_jobs.video_id
                        AND videos.video_status = 'active'
                  )
              )
            ORDER BY
                CASE WHEN ? = 1 AND status = 'queued' THEN 0 ELSE 1 END,
                CASE WHEN ? = 1 THEN COALESCE(NULLIF(next_retry_at, ''), created_at) ELSE created_at END ASC,
                created_at ASC
            LIMIT 1
            ''',
            (
                job_type,
                uses_scheduled_retry,
                now,
                uses_scheduled_retry,
                uses_scheduled_retry,
            ),
        ).fetchone()
        if row is None:
            conn.execute("COMMIT")
            return None
        if (
            row["status"] == "retry_wait"
            and row["next_retry_at"]
            and row["next_retry_at"] > now
        ):
            conn.execute("COMMIT")
            return None
        conn.execute(
            '''
            UPDATE system_jobs
            SET status = 'running', progress = ?, attempt = attempt + 1,
                error = '', started_at = ?, finished_at = '', next_retry_at = '', updated_at = ?
            WHERE id = ? AND status IN ('queued', 'retry_wait')
            ''',
            ("Đang khởi động", now, now, row["id"]),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return get_system_job(row["id"])


def claim_next_system_job_types(job_types: tuple[str, ...]) -> dict | None:
    """Atomically claim the oldest runnable job across a bounded type group."""

    from nexus_engine.services import drain_mode

    normalized_types = tuple(dict.fromkeys(str(item or "").strip() for item in job_types))
    normalized_types = tuple(item for item in normalized_types if item)
    if not normalized_types or drain_mode.is_drain_mode_active():
        return None
    if len(normalized_types) == 1:
        return claim_next_system_job(normalized_types[0])

    now = utc_now()
    type_placeholders = ", ".join("?" for _ in normalized_types)
    scheduled_types = tuple(
        item for item in normalized_types if item in SCHEDULED_RETRY_JOB_TYPES
    )
    if scheduled_types:
        scheduled_placeholders = ", ".join("?" for _ in scheduled_types)
        scheduled_expression = f"job_type IN ({scheduled_placeholders})"
    else:
        scheduled_expression = "0"

    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        params = (
            *normalized_types,
            *scheduled_types,
            now,
            *scheduled_types,
            *scheduled_types,
        )
        row = conn.execute(
            f'''
            SELECT * FROM system_jobs
            WHERE job_type IN ({type_placeholders}) AND cancel_requested = 0
              AND status IN ('queued', 'retry_wait')
              AND (
                  NOT ({scheduled_expression})
                  OR status = 'queued'
                  OR next_retry_at = '' OR next_retry_at <= ?
              )
              AND (
                  video_id IS NULL OR EXISTS (
                      SELECT 1 FROM videos
                      WHERE videos.id = system_jobs.video_id
                        AND videos.video_status = 'active'
                  )
              )
            ORDER BY
                CASE WHEN ({scheduled_expression}) AND status = 'queued' THEN 0 ELSE 1 END,
                CASE WHEN ({scheduled_expression})
                    THEN COALESCE(NULLIF(next_retry_at, ''), created_at)
                    ELSE created_at END ASC,
                created_at ASC
            LIMIT 1
            ''',
            params,
        ).fetchone()
        if row is None:
            conn.execute("COMMIT")
            return None
        if (
            row["status"] == "retry_wait"
            and row["next_retry_at"]
            and row["next_retry_at"] > now
        ):
            conn.execute("COMMIT")
            return None
        conn.execute(
            '''
            UPDATE system_jobs
            SET status = 'running', progress = ?, attempt = attempt + 1,
                error = '', started_at = ?, finished_at = '', next_retry_at = '', updated_at = ?
            WHERE id = ? AND status IN ('queued', 'retry_wait')
            ''',
            ("Đang khởi động", now, now, row["id"]),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return get_system_job(row["id"])


def recover_interrupted_system_jobs(job_type: str) -> int:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    c = conn.cursor()
    c.execute(
        '''
        UPDATE system_jobs
        SET status = CASE
                WHEN cancel_requested = 1 OR EXISTS (
                    SELECT 1 FROM videos
                    WHERE videos.id = system_jobs.video_id
                      AND videos.video_status = 'error'
                ) THEN 'canceled'
                ELSE 'queued'
            END,
            progress = CASE
                WHEN cancel_requested = 1 THEN 'Đã hủy khi ứng dụng khởi động lại'
                WHEN EXISTS (
                    SELECT 1 FROM videos
                    WHERE videos.id = system_jobs.video_id
                      AND videos.video_status = 'error'
                ) THEN 'Đã bỏ qua vì video ở trạng thái Lỗi'
                ELSE 'Đã khôi phục sau khi ứng dụng khởi động lại'
            END,
            finished_at = CASE
                WHEN cancel_requested = 1 OR EXISTS (
                    SELECT 1 FROM videos
                    WHERE videos.id = system_jobs.video_id
                      AND videos.video_status = 'error'
                ) THEN ? ELSE '' END,
            recovery_count = CASE
                WHEN cancel_requested = 1 OR EXISTS (
                    SELECT 1 FROM videos
                    WHERE videos.id = system_jobs.video_id
                      AND videos.video_status = 'error'
                ) THEN recovery_count
                ELSE recovery_count + 1
            END,
            next_retry_at = '',
            cancel_requested = 0,
            updated_at = ?
        WHERE job_type = ? AND status = 'running'
        ''',
        (now, now, job_type),
    )
    recovered = c.rowcount
    conn.commit()
    conn.close()
    return recovered


STEP_HUMAN_LABELS: dict[str, str] = {
    "flow_image_reconcile": "Đang chờ Google Flow tạo ảnh",
    "flow_video_reconcile": "Đang chờ Google Flow tạo video",
    "muse_media_generation": "Đang kết nối Muse AI",
    "youtube_transcript": "Đang lấy phụ đề YouTube",
    "chatgpt_start": "Đang soạn kịch bản ChatGPT",
    "comment_sync": "Đang đồng bộ bình luận YouTube",
    "browser_preflight": "Đang kiểm tra trình duyệt",
    "processing": "Đang xử lý trên YouTube",
    "preflight": "Đang chuẩn bị xuất bản",
}


def schedule_system_job_recovery(
    job_id: str,
    resume_from_step: str,
    delay_seconds: float,
    error: str,
    result_json: dict | None = None,
    progress: str | None = None,
) -> dict | None:
    retry_at = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=max(0.0, float(delay_seconds)))
    ).isoformat()
    if progress:
        progress_text = progress
    else:
        human_step = STEP_HUMAN_LABELS.get(resume_from_step, resume_from_step)
        if resume_from_step in STEP_HUMAN_LABELS:
            progress_text = f"{human_step}; sẽ tự tiếp tục"
        else:
            progress_text = f"Tạm dừng tại {human_step or 'bước gần nhất'}; sẽ tự thử lại"

    changes = {
        "status": "retry_wait",
        "progress": progress_text,
        "error": error,
        "resume_from_step": resume_from_step,
        "next_retry_at": retry_at,
        "cancel_requested": 0,
        "finished_at": "",
    }
    if result_json is not None:
        changes["result_json"] = result_json

    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT recovery_count FROM system_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        changes["recovery_count"] = int(row[0] or 0) + 1
        changes["updated_at"] = utc_now()
        assignments = ", ".join(f"{field} = ?" for field in changes)
        encoded_values = []
        for field, value in changes.items():
            if field in SYSTEM_JOB_JSON_FIELDS and not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False)
            encoded_values.append(value)
        conn.execute(
            f"UPDATE system_jobs SET {assignments} WHERE id = ?",
            (*encoded_values, job_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return get_system_job(job_id)


def has_claimable_system_jobs(job_type: str) -> bool:
    from nexus_engine.services import drain_mode
    if drain_mode.is_drain_mode_active():
        return False
    now = utc_now()
    uses_scheduled_retry = int(job_type in SCHEDULED_RETRY_JOB_TYPES)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute(
        '''
        SELECT status, next_retry_at FROM system_jobs
        WHERE job_type = ? AND cancel_requested = 0
          AND status IN ('queued', 'retry_wait')
          AND (
              ? = 0
              OR status = 'queued'
              OR next_retry_at = '' OR next_retry_at <= ?
          )
          AND (
              video_id IS NULL OR EXISTS (
                  SELECT 1 FROM videos
                  WHERE videos.id = system_jobs.video_id
                    AND videos.video_status = 'active'
              )
          )
        ORDER BY
            CASE WHEN ? = 1 AND status = 'queued' THEN 0 ELSE 1 END,
            CASE WHEN ? = 1 THEN COALESCE(NULLIF(next_retry_at, ''), created_at) ELSE created_at END ASC,
            created_at ASC
        LIMIT 1
        ''',
        (
            job_type,
            uses_scheduled_retry,
            now,
            uses_scheduled_retry,
            uses_scheduled_retry,
        ),
    )
    row = c.fetchone()
    conn.close()
    if row is None:
        return False
    return (
        row["status"] == "queued"
        or not row["next_retry_at"]
        or row["next_retry_at"] <= now
    )


def get_next_system_job_retry_delay(job_type: str) -> float | None:
    from nexus_engine.services import drain_mode
    if drain_mode.is_drain_mode_active():
        return None
    uses_scheduled_retry = int(job_type in SCHEDULED_RETRY_JOB_TYPES)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute(
        '''
        SELECT status, next_retry_at FROM system_jobs
        WHERE job_type = ? AND status IN ('queued', 'retry_wait')
          AND cancel_requested = 0
          AND (
              video_id IS NULL OR EXISTS (
                  SELECT 1 FROM videos
                  WHERE videos.id = system_jobs.video_id
                    AND videos.video_status = 'active'
              )
          )
        ORDER BY
            CASE WHEN ? = 1 AND status = 'queued' THEN 0 ELSE 1 END,
            CASE WHEN ? = 1 THEN COALESCE(NULLIF(next_retry_at, ''), created_at) ELSE created_at END ASC,
            created_at ASC
        LIMIT 1
        ''',
        (job_type, uses_scheduled_retry, uses_scheduled_retry),
    )
    row = c.fetchone()
    conn.close()
    if not row or row["status"] == "queued":
        return 0.0 if row else None
    if not row["next_retry_at"]:
        return None
    try:
        retry_at = datetime.datetime.fromisoformat(row["next_retry_at"])
    except (TypeError, ValueError):
        return 0.0
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    return max(0.0, (retry_at - now).total_seconds())


def force_stop_system_job(job_id: str) -> dict | None:
    job = get_system_job(job_id)
    if not job:
        return None
    return update_system_job(
        job_id,
        status="canceled",
        progress="Đã dừng cưỡng bức ngay lập tức",
        error="Bị buộc dừng ngay lập tức bởi người dùng.",
        cancel_requested=0,
        finished_at=utc_now(),
    )


def request_cancel_system_job(job_id: str) -> dict | None:
    job = get_system_job(job_id)
    if not job:
        return None
    if job["status"] in {"queued", "retry_wait", "paused"}:
        return update_system_job(
            job_id,
            status="canceled",
            progress="Đã hủy khỏi hàng đợi",
            cancel_requested=0,
            finished_at=utc_now(),
        )
    if job["status"] == "running":
        return update_system_job(
            job_id,
            progress="Đã nhận yêu cầu dừng; sẽ dừng tại điểm an toàn",
            cancel_requested=1,
        )
    return job


def pause_system_job(job_id: str) -> dict | None:
    job = get_system_job(job_id)
    if not job:
        return None
    if job["status"] not in {"queued", "retry_wait"}:
        raise ValueError("Chỉ có thể tạm dừng job đang chờ.")
    return update_system_job(
        job_id,
        status="paused",
        progress="Đã tạm dừng trong hàng đợi",
    )


def resume_system_job(job_id: str) -> dict | None:
    job = get_system_job(job_id)
    if not job:
        return None
    if job["status"] != "paused":
        raise ValueError("Chỉ có thể tiếp tục job đang tạm dừng.")
    changes = {
        "status": "queued",
        "progress": "Đang chờ sau khi tiếp tục",
        "next_retry_at": "",
    }
    if (job.get("result") or {}).get("attention_required"):
        changes.update({"result_json": {}, "error": "", "started_at": ""})
    return update_system_job(job_id, **changes)


def retry_system_job(job_id: str) -> dict | None:
    job = get_system_job(job_id)
    if not job:
        return None
    if job["status"] not in {"error", "failed", "canceled"}:
        raise ValueError("Chỉ có thể chạy lại job lỗi hoặc đã hủy.")
    if job.get("video_id") is not None:
        video = get_video(int(job["video_id"]))
        if video and video.get("video_status") == VIDEO_STATUS_ERROR:
            raise ValueError(
                "Video đang ở trạng thái Lỗi. Hãy khôi phục trạng thái trước."
            )
    return update_system_job(
        job_id,
        status="queued",
        progress="Đang chờ chạy lại",
        error="",
        result_json={},
        recovery_count=0,
        next_retry_at="",
        cancel_requested=0,
        finished_at="",
    )


def resume_system_job_from_checkpoint(
    job_id: str,
    resume_from_step: str,
) -> dict | None:
    job = get_system_job(job_id)
    if not job:
        return None
    if job["job_type"] != "video_generation":
        raise ValueError("Chỉ job tạo video mới có thể tiếp tục từ checkpoint.")
    if job["status"] not in {"error", "failed", "canceled"}:
        raise ValueError("Chỉ có thể tiếp tục job lỗi hoặc đã hủy.")
    if job.get("video_id") is None:
        raise ValueError("Job chưa gắn với video nên không thể tiếp tục checkpoint.")
    video = get_video(int(job["video_id"]))
    if video and video.get("video_status") == VIDEO_STATUS_ERROR:
        raise ValueError(
            "Video đang ở trạng thái Lỗi. Hãy khôi phục trạng thái trước."
        )
    normalized_step = str(resume_from_step or "checkpoint").strip() or "checkpoint"
    return update_system_job(
        job_id,
        status="queued",
        progress=f"Đang chờ tiếp tục từ checkpoint: {normalized_step}",
        error="",
        recovery_count=0,
        resume_from_step=normalized_step,
        next_retry_at="",
        cancel_requested=0,
        finished_at="",
    )


def get_system_job_queue_position(job_id: str) -> int | None:
    job = get_system_job(job_id)
    if not job or job["status"] != "queued":
        return None
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    c = conn.cursor()
    c.execute(
        '''
        SELECT COUNT(*) FROM system_jobs
        WHERE job_type = ? AND status = 'queued' AND cancel_requested = 0
          AND created_at <= ?
        ''',
        (job["job_type"], job["created_at"]),
    )
    position = int(c.fetchone()[0])
    conn.close()
    return position


SHORT_VIDEO_ITEM_MUTABLE_FIELDS = frozenset(
    {
        "status",
        "current_stage",
        "job_id",
        "manifest_json",
        "options_json",
        "error",
        "reviewed_at",
        "completed_at",
    }
)


def _decode_short_video_item(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    item = dict(row)
    try:
        item["manifest"] = json.loads(item.get("manifest_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        item["manifest"] = {}
    item.pop("manifest_json", None)
    try:
        item["options"] = json.loads(item.get("options_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        item["options"] = {}
    item.pop("options_json", None)
    return item


def create_short_video_item_with_job(
    *,
    item_id: str,
    project_key: str,
    profile_version: str,
    title: str,
    source_text: str,
    manifest: dict,
    job_id: str,
    payload: dict,
    voice_snapshot: dict,
    options: dict | None = None,
) -> tuple[dict, dict, bool]:
    """Atomically create an idempotent Short item and its first system job."""

    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM short_video_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if existing is not None:
            linked_job_id = str(existing["job_id"] or job_id)
            job_row = conn.execute(
                "SELECT * FROM system_jobs WHERE id = ?",
                (linked_job_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return (
                _decode_short_video_item(existing),
                _decode_system_job(job_row) or {},
                False,
            )

        voice_id = str(voice_snapshot.get("voice_id") or "")
        voice_name = str(voice_snapshot.get("voice_name") or "")
        provider_id = str(voice_snapshot.get("provider_id") or "omnivoice")
        voice_revision = max(1, int(voice_snapshot.get("voice_revision") or 1))
        manifest_json = json.dumps(manifest, ensure_ascii=False)
        options_json = json.dumps(options or {}, ensure_ascii=False)
        payload_json = json.dumps(payload, ensure_ascii=False)
        voice_json = json.dumps(voice_snapshot, ensure_ascii=False)
        conn.execute(
            '''
            INSERT INTO short_video_items (
                id, project_key, profile_version, title, source_text,
                status, current_stage, job_id, manifest_json, options_json, error,
                created_at, updated_at, reviewed_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', 'queued', ?, ?, ?, '', ?, ?, '', '')
            ''',
            (
                item_id,
                project_key,
                profile_version,
                title,
                source_text,
                job_id,
                manifest_json,
                options_json,
                now,
                now,
            ),
        )
        conn.execute(
            '''
            INSERT INTO system_jobs (
                id, job_type, status, title, progress, payload_json,
                result_json, error, video_id, prompt_version, voice_id,
                voice_name, tts_provider_id, voice_revision,
                voice_snapshot_json, created_at, updated_at
            ) VALUES (
                ?, 'short_video_generation', 'queued', ?,
                'Đang chờ tạo Short Video', ?, '{}', '', NULL, '', ?, ?, ?, ?, ?, ?, ?
            )
            ''',
            (
                job_id,
                title,
                payload_json,
                voice_id,
                voice_name,
                provider_id,
                voice_revision,
                voice_json,
                now,
                now,
            ),
        )
        item_row = conn.execute(
            "SELECT * FROM short_video_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        job_row = conn.execute(
            "SELECT * FROM system_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return _decode_short_video_item(item_row), _decode_system_job(job_row), True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def create_short_video_job(
    *,
    item_id: str,
    job_id: str,
    title: str,
    payload: dict,
    voice_snapshot: dict,
    stage: str,
    options: dict | None = None,
) -> tuple[dict, dict]:
    """Atomically link a follow-up generation job to an existing Short item."""

    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        item_row = conn.execute(
            "SELECT * FROM short_video_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if item_row is None:
            raise ValueError("Không tìm thấy Short Video.")
        active = conn.execute(
            '''
            SELECT id FROM system_jobs
            WHERE id = ? AND status IN ('queued', 'running', 'retry_wait', 'paused')
            ''',
            (str(item_row["job_id"] or ""),),
        ).fetchone()
        if active is not None:
            raise ValueError("Short Video đang có một job chưa kết thúc.")
        voice_id = str(voice_snapshot.get("voice_id") or "")
        voice_name = str(voice_snapshot.get("voice_name") or "")
        provider_id = str(voice_snapshot.get("provider_id") or "omnivoice")
        voice_revision = max(1, int(voice_snapshot.get("voice_revision") or 1))
        conn.execute(
            '''
            INSERT INTO system_jobs (
                id, job_type, status, title, progress, payload_json,
                result_json, error, video_id, prompt_version, voice_id,
                voice_name, tts_provider_id, voice_revision,
                voice_snapshot_json, created_at, updated_at
            ) VALUES (
                ?, 'short_video_generation', 'queued', ?,
                'Đang chờ xử lý Short Video', ?, '{}', '', NULL, '', ?, ?, ?, ?, ?, ?, ?
            )
            ''',
            (
                job_id,
                title,
                json.dumps(payload, ensure_ascii=False),
                voice_id,
                voice_name,
                provider_id,
                voice_revision,
                json.dumps(voice_snapshot, ensure_ascii=False),
                now,
                now,
            ),
        )
        if options is None:
            conn.execute(
                '''
                UPDATE short_video_items
                SET status = 'queued', current_stage = ?, job_id = ?, error = '',
                    updated_at = ?, completed_at = ''
                WHERE id = ?
                ''',
                (stage, job_id, now, item_id),
            )
        else:
            conn.execute(
                '''
                UPDATE short_video_items
                SET status = 'queued', current_stage = ?, job_id = ?, error = '',
                    options_json = ?, updated_at = ?, completed_at = ''
                WHERE id = ?
                ''',
                (stage, job_id, json.dumps(options, ensure_ascii=False), now, item_id),
            )
        updated_item = conn.execute(
            "SELECT * FROM short_video_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        job_row = conn.execute(
            "SELECT * FROM system_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return _decode_short_video_item(updated_item), _decode_system_job(job_row)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_short_video_item(item_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM short_video_items WHERE id = ?",
        (item_id,),
    ).fetchone()
    conn.close()
    return _decode_short_video_item(row)


def get_short_video_item_by_job(job_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM short_video_items WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    conn.close()
    return _decode_short_video_item(row)


def list_short_video_items(
    *,
    project_key: str = "",
    status: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    filters: list[str] = []
    params: list[object] = []
    if project_key:
        filters.append("project_key = ?")
        params.append(project_key)
    if status:
        statuses = [part.strip() for part in status.split(",") if part.strip()]
        if statuses:
            filters.append("status IN (" + ",".join("?" for _ in statuses) + ")")
            params.extend(statuses)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    normalized_limit = max(1, min(200, int(limit)))
    normalized_offset = max(0, int(offset))
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    total = int(
        conn.execute(
            "SELECT COUNT(*) FROM short_video_items" + where,
            params,
        ).fetchone()[0]
    )
    rows = conn.execute(
        "SELECT * FROM short_video_items"
        + where
        + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (*params, normalized_limit, normalized_offset),
    ).fetchall()
    conn.close()
    return {
        "items": [_decode_short_video_item(row) for row in rows],
        "total": total,
        "limit": normalized_limit,
        "offset": normalized_offset,
    }


def update_short_video_item(item_id: str, **changes) -> dict | None:
    invalid = set(changes) - SHORT_VIDEO_ITEM_MUTABLE_FIELDS
    if invalid:
        raise ValueError(f"Unsupported Short Video fields: {sorted(invalid)}")
    if not changes:
        return get_short_video_item(item_id)
    encoded = dict(changes)
    if "manifest_json" in encoded and not isinstance(encoded["manifest_json"], str):
        encoded["manifest_json"] = json.dumps(
            encoded["manifest_json"], ensure_ascii=False
        )
    if "options_json" in encoded and not isinstance(encoded["options_json"], str):
        encoded["options_json"] = json.dumps(
            encoded["options_json"], ensure_ascii=False
        )
    encoded["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in encoded)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        f"UPDATE short_video_items SET {assignments} WHERE id = ?",
        (*encoded.values(), item_id),
    )
    conn.commit()
    conn.close()
    return get_short_video_item(item_id)


def get_short_video_summary() -> dict:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        '''
        SELECT project_key,
               SUM(CASE WHEN status IN ('queued', 'processing', 'rendering') THEN 1 ELSE 0 END) AS running,
               SUM(CASE WHEN status = 'awaiting_review' THEN 1 ELSE 0 END) AS awaiting_review,
               SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
               SUM(CASE WHEN status IN ('error', 'needs_attention') THEN 1 ELSE 0 END) AS errors,
               COUNT(*) AS total
        FROM short_video_items
        GROUP BY project_key
        ORDER BY project_key
        '''
    ).fetchall()
    recent_errors = conn.execute(
        '''
        SELECT * FROM short_video_items
        WHERE status IN ('error', 'needs_attention')
        ORDER BY updated_at DESC LIMIT 10
        '''
    ).fetchall()
    conn.close()
    projects = {
        str(row["project_key"]): {
            "running": int(row["running"] or 0),
            "awaiting_review": int(row["awaiting_review"] or 0),
            "completed": int(row["completed"] or 0),
            "errors": int(row["errors"] or 0),
            "total": int(row["total"] or 0),
        }
        for row in rows
    }
    totals = {
        key: sum(project.get(key, 0) for project in projects.values())
        for key in ("running", "awaiting_review", "completed", "errors", "total")
    }
    return {
        "projects": projects,
        "totals": totals,
        "recent_errors": [_decode_short_video_item(row) for row in recent_errors],
    }

# Initialize tables when module is imported
init_db()


# =========================================================================
# Facebook Cross-Poster Database Methods
# =========================================================================


def _normalize_fb_crossposter_default_tags(value: object) -> list[str]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            value = parsed if isinstance(parsed, list) else re.split(r"[,\n]", value)
        except (TypeError, ValueError, json.JSONDecodeError):
            value = re.split(r"[,\n]", value)
    if not isinstance(value, list):
        return []

    normalized: list[str] = []
    seen: set[str] = set()
    for raw_tag in value:
        tag = re.sub(r"\s+", " ", str(raw_tag or "").strip().lstrip("#").strip())
        key = tag.casefold()
        if not tag or key in seen:
            continue
        seen.add(key)
        normalized.append(tag)
    return normalized


def _load_fb_crossposter_settings(page_id: str | None = None) -> dict:
    """Load one settings row, including encrypted fields for trusted backend callers."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = None
        if page_id and page_id.strip():
            row = conn.execute(
                "SELECT * FROM fb_crossposter_settings WHERE target_fb_page_id = ? LIMIT 1",
                (page_id.strip(),)
            ).fetchone()
        
        if not row and not (page_id and page_id.strip()):
            row = conn.execute(
                "SELECT * FROM fb_crossposter_settings ORDER BY id ASC LIMIT 1"
            ).fetchone()

        if not row and not (page_id and page_id.strip()):
            conn.execute("INSERT OR IGNORE INTO fb_crossposter_settings (id, lead_time_minutes) VALUES (1, 60)")
            conn.commit()
            row = conn.execute("SELECT * FROM fb_crossposter_settings WHERE id = 1").fetchone()
        
        data = dict(row) if row else {
            "target_fb_page_id": str(page_id or "").strip(),
            "target_access_token": "",
            "target_access_token_encrypted": "",
        }
        if isinstance(data.get("schedule_times_json"), str):
            try:
                data["schedule_times"] = json.loads(data["schedule_times_json"])
            except Exception:
                data["schedule_times"] = ["11:30", "19:30"]
        else:
            data["schedule_times"] = ["11:30", "19:30"]

        if isinstance(data.get("auto_sync_fixed_times_json"), str):
            try:
                data["auto_sync_fixed_times"] = json.loads(data["auto_sync_fixed_times_json"])
            except Exception:
                data["auto_sync_fixed_times"] = ["06:00", "18:00"]
        else:
            data["auto_sync_fixed_times"] = ["06:00", "18:00"]

        data["default_tags"] = _normalize_fb_crossposter_default_tags(
            data.get("default_tags_json", "[]")
        )
        data["convert_to_vertical"] = bool(data.get("convert_to_vertical"))
        data["lead_time_minutes"] = int(data.get("lead_time_minutes") or 60)
        data["upload_mode"] = str(data.get("upload_mode") or "browser").strip() or "browser"
        source_download_mode = str(
            data.get("source_download_mode") or "youtube_public"
        ).strip().lower()
        data["source_download_mode"] = (
            source_download_mode
            if source_download_mode in {"youtube_public", "youtube_studio"}
            else "youtube_public"
        )
        data["publication_timezone"] = str(
            data.get("publication_timezone") or "Asia/Ho_Chi_Minh"
        ).strip()
        return data
    finally:
        conn.close()


def _safe_fb_crossposter_settings(data: dict) -> dict:
    safe = dict(data or {})
    encrypted = str(safe.pop("target_access_token_encrypted", "") or "")
    legacy = str(safe.pop("target_access_token", "") or "")
    safe["target_access_token_configured"] = bool(encrypted or legacy)
    return safe


def get_fb_crossposter_settings(page_id: str | None = None) -> dict:
    """Return Cross-Poster settings without exposing the Page Access Token."""
    return _safe_fb_crossposter_settings(_load_fb_crossposter_settings(page_id))


def get_fb_crossposter_runtime_settings(page_id: str | None = None) -> dict:
    """Return settings with a decrypted token for backend-only Facebook operations."""
    from nexus_engine.services.secret_store import decrypt_secret

    data = _load_fb_crossposter_settings(page_id)
    encrypted = str(data.pop("target_access_token_encrypted", "") or "")
    legacy = str(data.pop("target_access_token", "") or "")
    data["target_access_token"] = decrypt_secret(encrypted or legacy)
    data["target_access_token_configured"] = bool(encrypted or legacy)
    return data


def list_all_crossposter_campaigns() -> list[dict]:
    """List all configured Fanpage campaigns with their queue counts."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM fb_crossposter_settings ORDER BY id ASC").fetchall()
        campaigns = []
        for r in rows:
            d = _safe_fb_crossposter_settings(dict(r))
            pid = d.get("target_fb_page_id", "")
            d["page_id"] = pid
            d["page_name"] = d.get("target_fb_page_name") or pid or "Default Fanpage"
            stats = get_fb_crossposter_stats(target_page_id=pid)
            d["stats"] = stats
            try:
                d["schedule_times"] = json.loads(d.get("schedule_times_json") or "[]")
            except Exception:
                d["schedule_times"] = ["11:30", "19:30"]
            d["default_tags"] = _normalize_fb_crossposter_default_tags(
                d.get("default_tags_json", "[]")
            )
            d["convert_to_vertical"] = bool(d.get("convert_to_vertical"))
            d["upload_mode"] = str(d.get("upload_mode") or "browser").strip() or "browser"
            source_download_mode = str(
                d.get("source_download_mode") or "youtube_public"
            ).strip().lower()
            d["source_download_mode"] = (
                source_download_mode
                if source_download_mode in {"youtube_public", "youtube_studio"}
                else "youtube_public"
            )
            campaigns.append(d)
        return campaigns
    finally:
        conn.close()


def save_fb_crossposter_settings(settings: dict, page_id: str | None = None) -> dict:
    """Save or update FB Cross-Poster settings for a specific Fanpage."""
    from nexus_engine.services.secret_store import encrypt_secret

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    now_iso = utc_now()
    target_page_id = (page_id or settings.get("target_fb_page_id") or "").strip()
    try:
        schedule_times = settings.get("schedule_times", ["11:30", "19:30"])
        schedule_times_json = json.dumps(schedule_times) if not isinstance(schedule_times, str) else schedule_times

        fixed_times = settings.get("auto_sync_fixed_times", ["06:00", "18:00"])
        fixed_times_json = json.dumps(fixed_times) if not isinstance(fixed_times, str) else fixed_times

        default_tags = _normalize_fb_crossposter_default_tags(
            settings.get("default_tags", [])
        )
        default_tags_json = json.dumps(default_tags, ensure_ascii=False)

        lead_time = int(settings.get("lead_time_minutes") or 60)
        upload_mode = str(settings.get("upload_mode") or "browser").strip() or "browser"
        source_download_mode = str(
            settings.get("source_download_mode") or "youtube_public"
        ).strip().lower()
        if source_download_mode not in {"youtube_public", "youtube_studio"}:
            raise ValueError("source_download_mode không hợp lệ")

        existing = None
        if target_page_id:
            existing = conn.execute(
                "SELECT id, target_fb_page_id, last_synced_at, "
                "target_access_token_encrypted "
                "FROM fb_crossposter_settings WHERE target_fb_page_id = ?",
                (target_page_id,)
            ).fetchone()

        if not existing:
            first_row = conn.execute(
                "SELECT id, target_fb_page_id, last_synced_at, "
                "target_access_token_encrypted "
                "FROM fb_crossposter_settings ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if first_row and (not target_page_id or not first_row["target_fb_page_id"]):
                existing = first_row

        last_synced_at_val = settings.get("last_synced_at")
        if last_synced_at_val is None and existing:
            last_synced_at_val = existing["last_synced_at"] if existing["last_synced_at"] is not None else ""
        elif last_synced_at_val is None:
            last_synced_at_val = ""

        supplied_token = str(settings.get("target_access_token") or "").strip()
        encrypted_token = (
            encrypt_secret(supplied_token)
            if supplied_token
            else str(existing["target_access_token_encrypted"] or "") if existing else ""
        )

        values = (
            settings.get("source_channel_id", ""),
            settings.get("source_channel_title", ""),
            settings.get("source_gpm_profile_id", ""),
            source_download_mode,
            target_page_id,
            settings.get("target_fb_page_name", ""),
            settings.get("target_gpm_profile_id", ""),
            encrypted_token,
            int(settings.get("daily_quota", 2)),
            schedule_times_json,
            lead_time,
            settings.get("post_template", ""),
            settings.get("sort_order_mode", "oldest_first"),
            1 if settings.get("auto_sync_enabled") else 0,
            settings.get("auto_sync_type", "interval"),
            int(settings.get("auto_sync_interval_hours", 6)),
            fixed_times_json,
            last_synced_at_val,
            1 if settings.get("auto_publish_enabled") else 0,
            1 if settings.get("convert_to_vertical") else 0,
            default_tags_json,
            upload_mode,
            str(settings.get("publication_timezone") or "Asia/Ho_Chi_Minh").strip(),
            now_iso,
        )

        if existing:
            conn.execute("""
                UPDATE fb_crossposter_settings SET
                    source_channel_id = ?,
                    source_channel_title = ?,
                    source_gpm_profile_id = ?,
                    source_download_mode = ?,
                    target_fb_page_id = ?,
                    target_fb_page_name = ?,
                    target_gpm_profile_id = ?,
                    target_access_token = '',
                    target_access_token_encrypted = ?,
                    daily_quota = ?,
                    schedule_times_json = ?,
                    lead_time_minutes = ?,
                    post_template = ?,
                    sort_order_mode = ?,
                    auto_sync_enabled = ?,
                    auto_sync_type = ?,
                    auto_sync_interval_hours = ?,
                    auto_sync_fixed_times_json = ?,
                    last_synced_at = ?,
                    auto_publish_enabled = ?,
                    convert_to_vertical = ?,
                    default_tags_json = ?,
                    upload_mode = ?,
                    publication_timezone = ?,
                    updated_at = ?
                WHERE id = ?
            """, (*values, existing["id"]))
        else:
            conn.execute("""
                INSERT INTO fb_crossposter_settings (
                    source_channel_id, source_channel_title, source_gpm_profile_id, source_download_mode,
                    target_fb_page_id, target_fb_page_name, target_gpm_profile_id,
                    target_access_token, target_access_token_encrypted,
                    daily_quota, schedule_times_json, lead_time_minutes, post_template,
                    sort_order_mode, auto_sync_enabled, auto_sync_type,
                    auto_sync_interval_hours, auto_sync_fixed_times_json,
                    last_synced_at, auto_publish_enabled, convert_to_vertical,
                    default_tags_json, upload_mode, publication_timezone, updated_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (*values, now_iso))
        conn.commit()
    finally:
        conn.close()
    return get_fb_crossposter_settings(page_id=target_page_id)


def upsert_fb_crossposter_queue_items(items: list[dict], target_page_id: str = "") -> dict:
    """Upsert YouTube videos into fb_crossposter_queue isolated by target_page_id.
    Preserves status for existing records. Returns count of inserted vs existing.
    """
    if not items:
        return {"inserted": 0, "existing": 0}

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    now_iso = utc_now()
    inserted_count = 0
    existing_count = 0
    target_pid = (target_page_id or "").strip()
    seen_in_batch: set[str] = set()

    try:
        for idx, item in enumerate(items):
            yt_id = item.get("youtube_id")
            if not yt_id:
                continue
            if yt_id in seen_in_batch:
                continue
            seen_in_batch.add(yt_id)
            tags = item.get("original_tags", [])
            tags_json = json.dumps(tags, ensure_ascii=False) if isinstance(tags, list) else str(tags)
            original_description = str(item.get("original_description") or "")

            existing = conn.execute(
                "SELECT id FROM fb_crossposter_queue WHERE youtube_id = ? AND target_page_id = ?",
                (yt_id, target_pid)
            ).fetchone()

            if existing:
                existing_count += 1
                conn.execute("""
                    UPDATE fb_crossposter_queue SET
                        original_title = ?,
                        original_description = CASE WHEN ? != '' THEN ? ELSE original_description END,
                        original_tags_json = CASE WHEN ? != '[]' THEN ? ELSE original_tags_json END,
                        fb_title = CASE 
                            WHEN fb_title = original_title OR fb_title = '' OR fb_title IS NULL OR status = 'scheduled' 
                            THEN ? 
                            ELSE fb_title 
                        END,
                        fb_description = CASE 
                            WHEN COALESCE(fb_description_source, '') != 'manual'
                            THEN ?
                            ELSE fb_description
                        END,
                        fb_description_source = CASE
                            WHEN COALESCE(fb_description_source, '') = 'manual' THEN 'manual'
                            ELSE 'auto'
                        END,
                        thumbnail_url = CASE WHEN ? != '' THEN ? ELSE thumbnail_url END,
                        youtube_upload_date = ?,
                        sort_order = ?,
                        updated_at = ?
                    WHERE id = ? AND status IN ('pending', 'scheduled')
                """, (
                    item.get("original_title", ""),
                    original_description,
                    original_description,
                    tags_json,
                    tags_json,
                    item.get("fb_title") or item.get("original_title", ""),
                    item.get("fb_description", ""),
                    item.get("thumbnail_url", ""),
                    item.get("thumbnail_url", ""),
                    item.get("youtube_upload_date", ""),
                    item.get("sort_order", idx + 1),
                    now_iso,
                    existing[0]
                ))
            else:
                try:
                    conn.execute("""
                        INSERT INTO fb_crossposter_queue (
                            target_page_id, youtube_id, youtube_url, original_title, original_description,
                            original_tags_json, thumbnail_url, youtube_upload_date,
                            fb_title, fb_description, fb_description_source, status, sort_order,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """, (
                        target_pid,
                        yt_id,
                        item.get("youtube_url", f"https://www.youtube.com/watch?v={yt_id}"),
                        item.get("original_title", ""),
                        item.get("original_description", ""),
                        tags_json,
                        item.get("thumbnail_url", ""),
                        item.get("youtube_upload_date", ""),
                        item.get("fb_title", item.get("original_title", "")),
                        item.get("fb_description", ""),
                        item.get("fb_description_source", "auto"),
                        item.get("sort_order", idx + 1),
                        now_iso,
                        now_iso
                    ))
                    inserted_count += 1
                except sqlite3.IntegrityError:
                    existing_count += 1
        conn.commit()
    finally:
        conn.close()

    return {"inserted": inserted_count, "existing": existing_count}


def get_fb_crossposter_queue(
    target_page_id: str = "",
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
    search: str = ""
) -> dict:
    """List queue items with pagination, filtering by target_page_id, and search."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        where_clauses = []
        params = []

        if target_page_id and target_page_id.strip():
            where_clauses.append("target_page_id = ?")
            params.append(target_page_id.strip())

        if status and status != "all":
            where_clauses.append("status = ?")
            params.append(status)

        if search.strip():
            where_clauses.append("(original_title LIKE ? OR fb_title LIKE ? OR youtube_id LIKE ?)")
            term = f"%{search.strip()}%"
            params.extend([term, term, term])

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        total_row = conn.execute(
            f"SELECT COUNT(*) as total FROM fb_crossposter_queue {where_sql}",
            params
        ).fetchone()
        total_items = total_row["total"] if total_row else 0

        offset = max(0, (page - 1) * page_size)
        query_params = list(params) + [page_size, offset]

        rows = conn.execute(f"""
            SELECT * FROM fb_crossposter_queue
            {where_sql}
            ORDER BY 
                CASE WHEN scheduled_publish_time > 0 THEN 0 ELSE 1 END,
                CASE WHEN scheduled_publish_time > 0 THEN scheduled_publish_time ELSE 9999999999 END ASC,
                sort_order ASC,
                id ASC
            LIMIT ? OFFSET ?
        """, query_params).fetchall()

        items = []
        for row in rows:
            d = dict(row)
            try:
                d["original_tags"] = json.loads(d.get("original_tags_json") or "[]")
            except Exception:
                d["original_tags"] = []
            items.append(d)

        return {
            "items": items,
            "total": total_items,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, (total_items + page_size - 1) // page_size)
        }
    finally:
        conn.close()


def get_fb_crossposter_queue_item(item_id: int) -> dict | None:
    """Get a single queue item by ID."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM fb_crossposter_queue WHERE id = ?", (item_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["original_tags"] = json.loads(d.get("original_tags_json") or "[]")
        except Exception:
            d["original_tags"] = []
        return d
    finally:
        conn.close()


def _ensure_fb_queue_ownership_columns(conn: sqlite3.Connection) -> None:
    """Make ownership metadata available for legacy and isolated databases."""
    existing = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(fb_crossposter_queue)")
    }
    definitions = {
        "active_job_id": "TEXT DEFAULT ''",
        "claimed_at": "TEXT DEFAULT ''",
        "last_error_id": "TEXT DEFAULT ''",
        "error_code": "TEXT DEFAULT ''",
        "error_retryable": "INTEGER DEFAULT 0",
    }
    for column, definition in definitions.items():
        if column not in existing:
            conn.execute(
                f"ALTER TABLE fb_crossposter_queue ADD COLUMN {column} {definition}"
            )


def enqueue_fb_crosspost_system_job(
    item_id: int,
    *,
    operation: str,
    publish_now: bool,
    title: str,
) -> tuple[dict, bool]:
    """Atomically claim one queue item and enqueue at most one active Facebook job."""
    normalized_operation = str(operation or "publish").strip() or "publish"
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_fb_queue_ownership_columns(conn)
        conn.execute("BEGIN IMMEDIATE")
        item = conn.execute(
            "SELECT * FROM fb_crossposter_queue WHERE id = ?",
            (int(item_id),),
        ).fetchone()
        if item is None:
            raise ValueError(f"Không tìm thấy video ID #{item_id} trong hàng đợi")

        active_job = None
        owner_id = str(item["active_job_id"] or "").strip()
        if owner_id:
            active_job = conn.execute(
                """
                SELECT * FROM system_jobs
                WHERE id = ? AND job_type = 'fb_crosspost'
                  AND status IN ('queued', 'running', 'retry_wait', 'paused')
                  AND cancel_requested = 0
                """,
                (owner_id,),
            ).fetchone()

        if active_job is None:
            candidates = conn.execute(
                """
                SELECT * FROM system_jobs
                WHERE job_type = 'fb_crosspost'
                  AND status IN ('queued', 'running', 'retry_wait', 'paused')
                  AND cancel_requested = 0
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall()
            for candidate in candidates:
                try:
                    payload = json.loads(candidate["payload_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    payload = {}
                if int(payload.get("item_id") or 0) == int(item_id):
                    active_job = candidate
                    owner_id = str(candidate["id"])
                    break

        if active_job is not None:
            if normalized_operation == "resume" and str(active_job["status"] or "") == "paused":
                try:
                    payload = json.loads(active_job["payload_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    payload = {}
                payload.update({
                    "item_id": int(item_id),
                    "operation": "resume",
                    "publish_now": bool(publish_now),
                })
                conn.execute(
                    """
                    UPDATE system_jobs
                    SET status = 'queued', progress = 'Đang chờ tiếp tục từ checkpoint',
                        payload_json = ?, error = '', started_at = '', finished_at = '',
                        next_retry_at = '', cancel_requested = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(payload, ensure_ascii=False), now, owner_id),
                )
            conn.execute(
                """
                UPDATE fb_crossposter_queue
                SET active_job_id = ?, claimed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (owner_id, now, now, int(item_id)),
            )
            conn.execute("COMMIT")
            existing = get_system_job(owner_id)
            if existing is None:
                raise RuntimeError("Không thể đọc lại system job Facebook đang hoạt động")
            return existing, False

        job_id = f"fb-pub-{int(item_id)}-{uuid.uuid4().hex[:12]}"
        payload = {
            "item_id": int(item_id),
            "youtube_id": str(item["youtube_id"] or ""),
            "target_page_id": str(item["target_page_id"] or ""),
            "operation": normalized_operation,
            "publish_now": bool(publish_now),
        }
        conn.execute(
            """
            INSERT INTO system_jobs (
                id, job_type, status, title, progress, payload_json,
                result_json, error, created_at, updated_at
            ) VALUES (?, 'fb_crosspost', 'queued', ?, 'Đang chờ trong hàng đợi', ?, '{}', '', ?, ?)
            """,
            (job_id, str(title or "Đăng chéo Facebook"), json.dumps(payload, ensure_ascii=False), now, now),
        )
        conn.execute(
            """
            UPDATE fb_crossposter_queue
            SET active_job_id = ?, claimed_at = ?, last_error_id = '',
                error_code = '', error_retryable = 0, updated_at = ?
            WHERE id = ?
            """,
            (job_id, now, now, int(item_id)),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    created = get_system_job(job_id)
    if created is None:
        raise RuntimeError("Không thể đọc lại system job Facebook vừa tạo")
    return created, True


def release_fb_crosspost_claim(
    item_id: int,
    job_id: str,
    *,
    error_id: str = "",
    error_code: str = "",
    retryable: bool = False,
) -> bool:
    """Release only the claim owned by job_id and optionally persist safe error metadata."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        _ensure_fb_queue_ownership_columns(conn)
        cursor = conn.execute(
            """
            UPDATE fb_crossposter_queue
            SET active_job_id = '', claimed_at = '', last_error_id = ?,
                error_code = ?, error_retryable = ?, updated_at = ?
            WHERE id = ? AND active_job_id = ?
            """,
            (
                str(error_id or ""),
                str(error_code or ""),
                1 if retryable else 0,
                utc_now(),
                int(item_id),
                str(job_id or ""),
            ),
        )
        conn.commit()
        return int(cursor.rowcount or 0) > 0
    finally:
        conn.close()


def claim_fb_crosspost_item_for_job(item_id: int, job_id: str) -> bool:
    """Attach an already-created active Facebook job to one unowned queue item."""
    clean_job_id = str(job_id or "").strip()
    if not clean_job_id:
        return False
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    try:
        _ensure_fb_queue_ownership_columns(conn)
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            """
            SELECT 1 FROM system_jobs
            WHERE id = ? AND job_type = 'fb_crosspost'
              AND status IN ('queued', 'running', 'retry_wait', 'paused')
              AND cancel_requested = 0
            """,
            (clean_job_id,),
        ).fetchone()
        if job is None:
            conn.execute("ROLLBACK")
            return False
        item = conn.execute(
            "SELECT active_job_id FROM fb_crossposter_queue WHERE id = ?",
            (int(item_id),),
        ).fetchone()
        if item is None:
            conn.execute("ROLLBACK")
            return False
        current_owner = str(item[0] or "").strip()
        if current_owner and current_owner != clean_job_id:
            owner_active = conn.execute(
                """
                SELECT 1 FROM system_jobs
                WHERE id = ? AND job_type = 'fb_crosspost'
                  AND status IN ('queued', 'running', 'retry_wait', 'paused')
                  AND cancel_requested = 0
                """,
                (current_owner,),
            ).fetchone()
            if owner_active is not None:
                conn.execute("ROLLBACK")
                return False
        now = utc_now()
        conn.execute(
            """
            UPDATE fb_crossposter_queue
            SET active_job_id = ?, claimed_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (clean_job_id, now, now, int(item_id)),
        )
        conn.execute("COMMIT")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def adopt_active_fb_crosspost_claims() -> int:
    """Attach legacy active Facebook jobs to queue ownership before orphan recovery."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    adopted = 0
    try:
        _ensure_fb_queue_ownership_columns(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE fb_crossposter_queue
            SET active_job_id = '', claimed_at = ''
            WHERE COALESCE(active_job_id, '') != ''
              AND NOT EXISTS (
                  SELECT 1 FROM system_jobs j
                  WHERE j.id = fb_crossposter_queue.active_job_id
                    AND j.job_type = 'fb_crosspost'
                    AND j.status IN ('queued', 'running', 'retry_wait', 'paused')
                    AND j.cancel_requested = 0
              )
            """
        )
        jobs = conn.execute(
            """
            SELECT id, payload_json FROM system_jobs
            WHERE job_type = 'fb_crosspost'
              AND status IN ('queued', 'running', 'retry_wait', 'paused')
              AND cancel_requested = 0
            ORDER BY created_at ASC, id ASC
            """
        ).fetchall()
        for job in jobs:
            try:
                payload = json.loads(job["payload_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            item_id = int(payload.get("item_id") or 0)
            if not item_id:
                continue
            cursor = conn.execute(
                """
                UPDATE fb_crossposter_queue
                SET active_job_id = ?, claimed_at = CASE
                        WHEN COALESCE(claimed_at, '') = '' THEN ? ELSE claimed_at END,
                    updated_at = ?
                WHERE id = ? AND COALESCE(active_job_id, '') IN ('', ?)
                """,
                (str(job["id"]), utc_now(), utc_now(), item_id, str(job["id"])),
            )
            adopted += int(cursor.rowcount or 0)
        conn.execute("COMMIT")
        return adopted
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def update_fb_crossposter_queue_item(item_id: int, fields: dict) -> bool:
    """Update specific fields of a queue item."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        allowed = {
            "fb_title", "fb_description", "status", "scheduled_publish_time",
            "fb_post_id", "error_message", "sort_order", "file_size_bytes", "target_page_id",
            "original_title", "original_description", "original_tags_json", "thumbnail_url",
            "fb_description_source", "meta_published", "meta_video_status",
            "meta_scheduled_publish_time", "meta_status_json", "meta_verified_at",
            "meta_state", "meta_state_since", "meta_error_message",
            "upload_session_id", "upload_video_id", "upload_phase",
            "upload_retry_count", "upload_next_retry_at", "previous_fb_post_id",
            "cleanup_status", "repair_history_json",
            "checkpoint_phase", "checkpoint_data_json", "checkpoint_screenshot", "can_resume",
            "active_job_id", "claimed_at", "last_error_id", "error_code", "error_retryable",
        }
        updates = []
        values = []
        for k, v in fields.items():
            if k in allowed:
                updates.append(f"{k} = ?")
                values.append(v)
        
        if not updates:
            return False

        updates.append("updated_at = ?")
        values.append(utc_now())
        values.append(item_id)

        sql = f"UPDATE fb_crossposter_queue SET {', '.join(updates)} WHERE id = ?"
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(sql, values)
            conn.commit()
            return cur.rowcount > 0
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ValueError("Thời điểm đăng này đã được một video khác giữ trên cùng Fanpage") from exc
    finally:
        conn.close()


def update_fb_checkpoint(
    item_id: int,
    phase: str,
    *,
    status: str | None = None,
    checkpoint_data: dict | None = None,
    screenshot_path: str | None = None,
    can_resume: bool = True,
    error_message: str | None = None,
) -> bool:
    """Record a checkpoint phase update with optional asset metadata and error screenshot."""
    fields: dict[str, Any] = {
        "checkpoint_phase": str(phase or "").strip(),
        "can_resume": 1 if can_resume else 0,
    }
    if status is not None:
        fields["status"] = status
    if checkpoint_data is not None:
        fields["checkpoint_data_json"] = json.dumps(checkpoint_data, ensure_ascii=False)
    if screenshot_path is not None:
        fields["checkpoint_screenshot"] = str(screenshot_path or "").strip()
    if error_message is not None:
        fields["error_message"] = str(error_message or "").strip()
        fields["meta_error_message"] = str(error_message or "").strip()
    return update_fb_crossposter_queue_item(item_id, fields)


def reset_fb_checkpoint(item_id: int) -> bool:
    """Reset checkpoint state back to fresh pending/scheduled state."""
    return update_fb_crossposter_queue_item(item_id, {
        "checkpoint_phase": "",
        "checkpoint_data_json": "{}",
        "checkpoint_screenshot": "",
        "can_resume": 0,
        "error_message": "",
        "meta_error_message": "",
        "meta_state": "",
        "status": "pending",
    })


def append_fb_recovery_history(item_id: int, event: str, details: dict | None = None) -> None:
    """Append a bounded, non-secret recovery audit event to one queue item."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT repair_history_json FROM fb_crossposter_queue WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Không tìm thấy video ID #{item_id} trong hàng đợi")
        try:
            history = json.loads(row[0] or "[]")
        except (TypeError, ValueError):
            history = []
        if not isinstance(history, list):
            history = []
        history.append({
            "event": str(event or "unknown"),
            "at": utc_now(),
            "details": details or {},
        })
        conn.execute(
            "UPDATE fb_crossposter_queue SET repair_history_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(history[-50:], ensure_ascii=False), utc_now(), item_id),
        )
        conn.commit()
    finally:
        conn.close()


def _ensure_fb_meta_calendar_occupancy_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fb_meta_calendar_occupancy (
            target_page_id TEXT NOT NULL,
            scheduled_publish_time INTEGER NOT NULL,
            title TEXT DEFAULT '',
            source TEXT NOT NULL DEFAULT 'meta_calendar',
            synced_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (target_page_id, scheduled_publish_time)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fb_meta_calendar_page_time "
        "ON fb_meta_calendar_occupancy(target_page_id, scheduled_publish_time)"
    )


def replace_fb_meta_calendar_occupancy(
    target_page_id: str,
    slots: list[dict],
    *,
    source: str = "meta_calendar",
) -> int:
    """Atomically replace one Fanpage's verified Meta Calendar occupancy."""
    page_id = str(target_page_id or "").strip()
    if not page_id:
        raise ValueError("Thiếu Fanpage ID khi đồng bộ lịch Meta")
    normalized: dict[int, str] = {}
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        try:
            scheduled_time = int(slot.get("scheduled_publish_time") or 0)
        except (TypeError, ValueError):
            continue
        if scheduled_time <= 0:
            continue
        normalized[scheduled_time] = str(slot.get("title") or "").strip()[:500]

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_fb_meta_calendar_occupancy_table(conn)
        conn.execute(
            "DELETE FROM fb_meta_calendar_occupancy WHERE target_page_id = ?",
            (page_id,),
        )
        synced_at = utc_now()
        conn.executemany(
            """
            INSERT INTO fb_meta_calendar_occupancy (
                target_page_id, scheduled_publish_time, title, source, synced_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            [
                (page_id, scheduled_time, title, str(source or "meta_calendar"), synced_at)
                for scheduled_time, title in sorted(normalized.items())
            ],
        )
        conn.commit()
        return len(normalized)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_fb_meta_calendar_occupancy(
    target_page_id: str,
    *,
    earliest_ts: int = 0,
    latest_ts: int = 0,
) -> list[dict]:
    """Return the latest verified occupancy snapshot for one Fanpage."""
    page_id = str(target_page_id or "").strip()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_fb_meta_calendar_occupancy_table(conn)
        filters = ["target_page_id = ?"]
        params: list[object] = [page_id]
        if int(earliest_ts or 0) > 0:
            filters.append("scheduled_publish_time >= ?")
            params.append(int(earliest_ts))
        if int(latest_ts or 0) > 0:
            filters.append("scheduled_publish_time <= ?")
            params.append(int(latest_ts))
        rows = conn.execute(
            f"""
            SELECT target_page_id, scheduled_publish_time, title, source, synced_at
            FROM fb_meta_calendar_occupancy
            WHERE {' AND '.join(filters)}
            ORDER BY scheduled_publish_time ASC
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def fb_meta_calendar_slot_is_occupied(
    target_page_id: str,
    scheduled_publish_time: int,
    *,
    tolerance_seconds: int = 15 * 60,
) -> bool:
    """Return whether a verified Meta Calendar card occupies this local slot."""
    page_id = str(target_page_id or "").strip()
    scheduled_time = int(scheduled_publish_time or 0)
    if not page_id or scheduled_time <= 0:
        return False
    tolerance = max(0, int(tolerance_seconds))
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        _ensure_fb_meta_calendar_occupancy_table(conn)
        row = conn.execute(
            """
            SELECT 1
            FROM fb_meta_calendar_occupancy
            WHERE target_page_id = ?
              AND scheduled_publish_time >= ?
              AND scheduled_publish_time <= ?
            LIMIT 1
            """,
            (page_id, scheduled_time - tolerance, scheduled_time + tolerance),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def reserve_next_fb_queue_slot(
    item_id: int,
    *,
    minimum_lead_minutes: int = 30,
    clear_meta_object: bool = False,
    max_horizon_days: int = META_MAX_SCHEDULE_AHEAD_DAYS,
    now_utc: datetime.datetime | None = None,
) -> int:
    """Atomically reserve the next configured free slot for an item on its Fanpage."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        item = conn.execute(
            "SELECT * FROM fb_crossposter_queue WHERE id = ?",
            (item_id,),
        ).fetchone()
        if item is None:
            raise ValueError(f"Không tìm thấy video ID #{item_id} trong hàng đợi")
        page_id = str(item["target_page_id"] or "").strip()
        settings = conn.execute(
            "SELECT * FROM fb_crossposter_settings WHERE target_fb_page_id = ? ORDER BY id LIMIT 1",
            (page_id,),
        ).fetchone()
        try:
            configured_times = json.loads(
                (settings["schedule_times_json"] if settings else "") or '["11:30", "19:30"]'
            )
        except (TypeError, ValueError):
            configured_times = ["11:30", "19:30"]
        valid_times: list[datetime.time] = []
        for value in configured_times if isinstance(configured_times, list) else []:
            try:
                hour, minute = (int(part) for part in str(value).split(":", 1))
                valid_times.append(datetime.time(hour=hour, minute=minute))
            except (TypeError, ValueError):
                continue
        if not valid_times:
            raise ValueError("Fanpage chưa có khung giờ đăng hợp lệ")
        valid_times.sort()
        daily_quota = max(1, int((settings["daily_quota"] if settings else 0) or len(valid_times)))
        valid_times = valid_times[:daily_quota]
        timezone_name = str(
            settings["publication_timezone"] if settings else "Asia/Ho_Chi_Minh"
        ).strip() or "Asia/Ho_Chi_Minh"
        publication_zone = _publication_zone(timezone_name)
        configured_lead = int((settings["lead_time_minutes"] if settings else 0) or 0)
        lead_minutes = max(30, int(minimum_lead_minutes), configured_lead)
        now_value = now_utc or datetime.datetime.now(datetime.timezone.utc)
        if now_value.tzinfo is None:
            now_value = now_value.replace(tzinfo=datetime.timezone.utc)
        now_value = now_value.astimezone(datetime.timezone.utc)
        local_now = now_value.astimezone(publication_zone)
        earliest_ts, latest_ts = meta_schedule_window_epochs(
            now_utc=now_value,
            minimum_lead_minutes=lead_minutes,
        )

        occupied_rows = conn.execute(
            """
            SELECT id, status, scheduled_publish_time, meta_scheduled_publish_time,
                   fb_post_id, upload_video_id, upload_session_id,
                   checkpoint_phase, can_resume, meta_state
            FROM fb_crossposter_queue
            WHERE id != ? AND COALESCE(target_page_id, '') = ?
              AND (
                    status IN (
                        'scheduled', 'downloading', 'uploading', 'verifying', 'processing',
                        'retryable', 'meta_scheduled', 'schedule_mismatch', 'stalled'
                    )
                    OR COALESCE(can_resume, 0) = 1
                    OR COALESCE(fb_post_id, '') != ''
                  )
            """,
            (item_id, page_id),
        ).fetchall()
        occupied = {
            int(value)
            for row in occupied_rows
            for value in (row["scheduled_publish_time"], row["meta_scheduled_publish_time"])
            if earliest_ts <= int(value or 0) <= latest_ts
        }
        _ensure_fb_meta_calendar_occupancy_table(conn)
        remote_occupied_rows = conn.execute(
            """
            SELECT scheduled_publish_time
            FROM fb_meta_calendar_occupancy
            WHERE target_page_id = ?
              AND scheduled_publish_time >= ?
              AND scheduled_publish_time <= ?
            """,
            (page_id, earliest_ts, latest_ts),
        ).fetchall()
        remote_occupied = {
            int(row["scheduled_publish_time"])
            for row in remote_occupied_rows
            if int(row["scheduled_publish_time"] or 0) > 0
        }
        occupied.update(remote_occupied)
        remote_schedule_frontier = max(remote_occupied, default=0)

        reserved_ts = 0
        candidate_slots: list[int] = []
        horizon_limit = max(1, min(int(max_horizon_days), META_MAX_SCHEDULE_AHEAD_DAYS))
        for day_offset in range(horizon_limit + 1):
            target_date = local_now.date() + datetime.timedelta(days=day_offset)
            for slot_time in valid_times:
                candidate_ts = _local_slot_epoch(target_date, slot_time, publication_zone)
                if candidate_ts is None:
                    continue
                if candidate_ts < earliest_ts or candidate_ts > latest_ts:
                    continue
                if candidate_ts <= remote_schedule_frontier:
                    continue
                candidate_slots.append(candidate_ts)
                if any(abs(candidate_ts - occupied_ts) < 900 for occupied_ts in occupied):
                    continue
                reserved_ts = candidate_ts
                break
            if reserved_ts:
                break
        if not reserved_ts:
            candidate_slot_set = set(candidate_slots)
            evictable_rows = [
                row
                for row in occupied_rows
                if str(row["status"] or "") == "scheduled"
                and int(row["scheduled_publish_time"] or 0) in candidate_slot_set
                and not str(row["fb_post_id"] or "").strip()
                and not str(row["upload_video_id"] or "").strip()
                and not str(row["upload_session_id"] or "").strip()
                and int(row["meta_scheduled_publish_time"] or 0) == 0
                and str(row["checkpoint_phase"] or "") != "CP8_SUBMITTED"
                and int(row["can_resume"] or 0) == 0
                and str(row["meta_state"] or "") != "scheduled"
            ]
            if evictable_rows:
                displaced = max(
                    evictable_rows,
                    key=lambda row: int(row["scheduled_publish_time"] or 0),
                )
                reserved_ts = int(displaced["scheduled_publish_time"])
                conn.execute(
                    """
                    UPDATE fb_crossposter_queue
                    SET scheduled_publish_time = 0, status = 'pending', updated_at = ?
                    WHERE id = ?
                    """,
                    (utc_now(), int(displaced["id"])),
                )
        if not reserved_ts:
            raise MetaScheduleCapacityError(
                f"Không còn slot Facebook trống trong {META_MAX_SCHEDULE_AHEAD_DAYS} ngày tới"
            )

        previous_video_id = str(item["fb_post_id"] or "")
        assignments = [
            "scheduled_publish_time = ?",
            "status = 'scheduled'",
            "error_message = ''",
            "updated_at = ?",
        ]
        values: list[object] = [reserved_ts, utc_now()]
        if clear_meta_object:
            assignments.extend([
                "previous_fb_post_id = ?",
                "fb_post_id = ''",
                "meta_published = NULL",
                "meta_video_status = ''",
                "meta_scheduled_publish_time = 0",
                "meta_status_json = '{}'",
                "meta_verified_at = ''",
                "meta_state = ''",
                "meta_state_since = ''",
                "meta_error_message = ''",
                "cleanup_status = 'deleted'",
                "upload_session_id = ''",
                "upload_video_id = ''",
                "upload_phase = ''",
                "upload_retry_count = 0",
                "upload_next_retry_at = ''",
            ])
            values.append(previous_video_id)
        values.append(item_id)
        conn.execute(
            f"UPDATE fb_crossposter_queue SET {', '.join(assignments)} WHERE id = ?",
            values,
        )
        conn.commit()
        return reserved_ts
    except sqlite3.IntegrityError as exc:
        if conn.in_transaction:
            conn.rollback()
        raise ValueError("Slot vừa được video khác giữ; vui lòng thử lại") from exc
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def adopt_fb_meta_schedule(item_id: int) -> int:
    """Make the verified Meta schedule authoritative for one queue item."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT meta_scheduled_publish_time FROM fb_crossposter_queue WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Không tìm thấy video ID #{item_id} trong hàng đợi")
        meta_schedule = int(row["meta_scheduled_publish_time"] or 0)
        if meta_schedule <= int(datetime.datetime.now(datetime.timezone.utc).timestamp()):
            raise ValueError("Meta không có lịch tương lai hợp lệ để đồng bộ")
        conn.execute(
            """
            UPDATE fb_crossposter_queue
            SET scheduled_publish_time = ?, status = 'meta_scheduled',
                meta_state = 'meta_scheduled', meta_error_message = '', error_message = '',
                updated_at = ?
            WHERE id = ?
            """,
            (meta_schedule, utc_now(), item_id),
        )
        conn.commit()
        return meta_schedule
    except sqlite3.IntegrityError as exc:
        if conn.in_transaction:
            conn.rollback()
        raise ValueError("Lịch Meta đang trùng slot được video khác giữ") from exc
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def delete_fb_crossposter_queue_item(item_id: int) -> bool:
    """Delete a queue item by ID."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        cur = conn.execute("DELETE FROM fb_crossposter_queue WHERE id = ?", (item_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def clear_fb_crossposter_queue(target_page_id: str = "", only_pending: bool = False) -> int:
    """Clear queue items for a target_page_id."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        where_clauses = []
        params = []
        if target_page_id and target_page_id.strip():
            where_clauses.append("target_page_id = ?")
            params.append(target_page_id.strip())
        if only_pending:
            where_clauses.append("status IN ('pending', 'error')")
        
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        cur = conn.execute(f"DELETE FROM fb_crossposter_queue {where_sql}", params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def recalculate_fb_queue_schedule(
    daily_quota: int,
    times_list: list[str],
    target_page_id: str = "",
    start_date: datetime.date | None = None,
    sort_order_mode: str = "oldest_first",
    timezone_name: str = "Asia/Ho_Chi_Minh",
    now_utc: datetime.datetime | None = None,
    max_horizon_days: int = META_MAX_SCHEDULE_AHEAD_DAYS,
) -> int:
    """Recalculate local and retryable queue items with collision prevention."""
    if daily_quota <= 0 or not times_list:
        return 0

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        target_pid = (target_page_id or "").strip()
        where_sql = """
            WHERE status IN ('pending', 'scheduled', 'error', 'failed', 'missing')
              AND (fb_post_id IS NULL OR fb_post_id = '')
              AND (upload_video_id IS NULL OR upload_video_id = '')
              AND COALESCE(can_resume, 0) = 0
              AND (checkpoint_phase IS NULL OR checkpoint_phase != 'CP8_SUBMITTED')
              AND status != 'meta_scheduled'
              AND (meta_state IS NULL OR meta_state != 'scheduled')
        """
        params = []
        if target_pid:
            where_sql += " AND target_page_id = ?"
            params.append(target_pid)
        else:
            where_sql += " AND (target_page_id = '' OR target_page_id IS NULL)"

        if str(sort_order_mode).strip().lower() == "newest_first":
            order_by_sql = """
                CASE WHEN youtube_upload_date != '' AND youtube_upload_date IS NOT NULL THEN youtube_upload_date ELSE '' END DESC,
                sort_order DESC,
                id DESC
            """
        else:
            order_by_sql = """
                CASE WHEN youtube_upload_date != '' AND youtube_upload_date IS NOT NULL THEN youtube_upload_date ELSE '99999999' END ASC,
                sort_order ASC,
                id ASC
            """

        rows = conn.execute(f"""
            SELECT id FROM fb_crossposter_queue
            {where_sql}
            ORDER BY {order_by_sql}
        """, params).fetchall()

        if not rows:
            return 0

        # Reset local-only items first to prevent intermediate unique-slot collisions.
        # Overflow remains pending instead of receiving a date Meta will reject.
        placeholders = ",".join("?" for _ in rows)
        conn.execute(
            f"""
            UPDATE fb_crossposter_queue
            SET scheduled_publish_time = 0, status = 'pending', updated_at = ?
            WHERE id IN ({placeholders})
            """,
            [utc_now(), *[r[0] for r in rows]],
        )

        publication_zone = _publication_zone(timezone_name)
        now_value = now_utc or datetime.datetime.now(datetime.timezone.utc)
        if now_value.tzinfo is None:
            now_value = now_value.replace(tzinfo=datetime.timezone.utc)
        now_value = now_value.astimezone(datetime.timezone.utc)
        local_now = now_value.astimezone(publication_zone)
        current_date = start_date or local_now.date()
        earliest_ts, latest_ts = meta_schedule_window_epochs(
            now_utc=now_value,
            minimum_lead_minutes=META_MIN_SCHEDULE_LEAD_MINUTES,
        )
        time_slots: list[datetime.time] = []
        for raw_time in times_list:
            try:
                hour, minute = (int(part) for part in str(raw_time).split(":", 1))
                time_slots.append(datetime.time(hour=hour, minute=minute))
            except (TypeError, ValueError):
                continue
        time_slots = sorted(time_slots)[:daily_quota]
        if not time_slots:
            raise ValueError("Fanpage chưa có khung giờ đăng hợp lệ")
        # 1. Collect all occupied slots (published, in-flight, or already uploaded to Meta Cloud with future publish time, excluding rows to be rescheduled)
        row_ids = [r[0] for r in rows]
        occ_params = [earliest_ts, latest_ts]
        id_exclusion_sql = f"AND id NOT IN ({placeholders})"
        occ_params.extend(row_ids)

        occ_where = f"WHERE scheduled_publish_time >= ? AND scheduled_publish_time <= ? {id_exclusion_sql} AND ((fb_post_id IS NOT NULL AND fb_post_id != '') OR COALESCE(can_resume, 0) = 1 OR status IN ('scheduled', 'downloading', 'uploading', 'verifying', 'processing', 'retryable', 'meta_scheduled', 'schedule_mismatch', 'stalled', 'published'))"
        if target_pid:
            occ_where += " AND target_page_id = ?"
            occ_params.append(target_pid)
        else:
            occ_where += " AND (target_page_id = '' OR target_page_id IS NULL)"

        occupied_rows = conn.execute(f"""
            SELECT scheduled_publish_time FROM fb_crossposter_queue
            {occ_where}
        """, occ_params).fetchall()

        occupied_slots: set[int] = {r[0] for r in occupied_rows if r[0] and r[0] > 0}
        _ensure_fb_meta_calendar_occupancy_table(conn)
        remote_occupied_rows = conn.execute(
            """
            SELECT scheduled_publish_time
            FROM fb_meta_calendar_occupancy
            WHERE target_page_id = ?
              AND scheduled_publish_time >= ?
              AND scheduled_publish_time <= ?
            """,
            (target_pid, earliest_ts, latest_ts),
        ).fetchall()
        remote_occupied_slots = {
            int(row[0])
            for row in remote_occupied_rows
            if int(row[0] or 0) > 0
        }
        occupied_slots.update(remote_occupied_slots)
        remote_schedule_frontier = max(remote_occupied_slots, default=0)

        horizon_limit = max(1, min(int(max_horizon_days), META_MAX_SCHEDULE_AHEAD_DAYS))
        available_slots: list[int] = []
        for date_offset in range(horizon_limit + 1):
            target_date = current_date + datetime.timedelta(days=date_offset)
            for slot_time in time_slots:
                candidate_ts = _local_slot_epoch(target_date, slot_time, publication_zone)
                if candidate_ts is None:
                    continue
                if candidate_ts < earliest_ts or candidate_ts > latest_ts:
                    continue
                if candidate_ts <= remote_schedule_frontier:
                    continue
                if any(abs(candidate_ts - occ_ts) < 900 for occ_ts in occupied_slots):
                    continue
                available_slots.append(candidate_ts)
                occupied_slots.add(candidate_ts)

        updated_count = 0
        for row, scheduled_ts in zip(rows, available_slots):
            item_id = row[0]
            conn.execute("""
                UPDATE fb_crossposter_queue
                SET scheduled_publish_time = ?, status = 'scheduled', error_message = '', updated_at = ?
                WHERE id = ?
            """, (scheduled_ts, utc_now(), item_id))
            updated_count += 1

        conn.commit()
        return updated_count
    finally:
        conn.close()


def reset_fb_queue_schedules_outside_meta_window(
    target_page_id: str = "",
    *,
    now_utc: datetime.datetime | None = None,
) -> dict[str, int]:
    """Reset local-only schedules beyond Meta's safe window without clearing checkpoints."""
    _, latest_ts = meta_schedule_window_epochs(now_utc=now_utc)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        where_sql = """
            WHERE scheduled_publish_time > ?
              AND COALESCE(fb_post_id, '') = ''
              AND COALESCE(upload_video_id, '') = ''
              AND COALESCE(meta_scheduled_publish_time, 0) = 0
              AND COALESCE(checkpoint_phase, '') != 'CP8_SUBMITTED'
              AND COALESCE(meta_state, '') != 'scheduled'
        """
        params: list[object] = [latest_ts]
        target_pid = str(target_page_id or "").strip()
        if target_pid:
            where_sql += " AND target_page_id = ?"
            params.append(target_pid)

        affected = conn.execute(
            f"SELECT id, status, COALESCE(can_resume, 0) AS can_resume FROM fb_crossposter_queue {where_sql}",
            params,
        ).fetchall()
        if not affected:
            conn.commit()
            return {"reset_count": 0, "pending_count": 0, "checkpoint_count": 0}

        ids = [int(row["id"]) for row in affected]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"""
            UPDATE fb_crossposter_queue
            SET scheduled_publish_time = 0,
                status = CASE
                    WHEN status = 'checkpoint_paused' THEN status
                    WHEN COALESCE(can_resume, 0) = 1 THEN 'checkpoint_paused'
                    ELSE 'pending'
                END,
                updated_at = ?
            WHERE id IN ({placeholders})
            """,
            [utc_now(), *ids],
        )
        conn.commit()
        checkpoint_count = sum(
            1
            for row in affected
            if row["status"] == "checkpoint_paused" or int(row["can_resume"] or 0) == 1
        )
        return {
            "reset_count": len(ids),
            "pending_count": len(ids) - checkpoint_count,
            "checkpoint_count": checkpoint_count,
        }
    finally:
        conn.close()


def pause_interrupted_fb_queue_checkpoints(
    *,
    stale_after_seconds: int | None = None,
) -> int:
    """Pause resumable pre-Meta work only when no active Facebook job owns it."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        _ensure_fb_queue_ownership_columns(conn)
        stale_clause = ""
        params: list[object] = [utc_now()]
        if stale_after_seconds is not None:
            cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
                seconds=max(1, int(stale_after_seconds))
            )
            stale_clause = " AND COALESCE(updated_at, '') <= ?"
            params.append(cutoff.isoformat())
        has_system_jobs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'system_jobs'"
        ).fetchone() is not None
        owner_clause = ""
        if has_system_jobs:
            owner_clause = """
              AND (
                    COALESCE(active_job_id, '') = ''
                    OR NOT EXISTS (
                        SELECT 1 FROM system_jobs j
                        WHERE j.id = fb_crossposter_queue.active_job_id
                          AND j.job_type = 'fb_crosspost'
                          AND j.status IN ('queued', 'running', 'retry_wait', 'paused')
                          AND j.cancel_requested = 0
                    )
                  )
            """
        cursor = conn.execute(
            f"""
            UPDATE fb_crossposter_queue
            SET status = 'checkpoint_paused',
                scheduled_publish_time = 0,
                can_resume = 1,
                active_job_id = '',
                claimed_at = '',
                error_code = 'FB_CHECKPOINT_PAUSED',
                error_retryable = 1,
                error_message = CASE
                    WHEN COALESCE(error_message, '') = ''
                    THEN 'Tác vụ trước bị gián đoạn; có thể tiếp tục từ checkpoint đã lưu.'
                    ELSE error_message
                END,
                updated_at = ?
            WHERE status IN (
                    'downloading', 'uploading', 'verifying', 'processing',
                    'checkpoint_paused'
                  )
              AND COALESCE(checkpoint_phase, '') != ''
              AND COALESCE(checkpoint_phase, '') != 'CP8_SUBMITTED'
              AND COALESCE(fb_post_id, '') = ''
              AND COALESCE(upload_session_id, '') = ''
              AND COALESCE(upload_video_id, '') = ''
              AND COALESCE(meta_scheduled_publish_time, 0) = 0
              AND COALESCE(meta_state, '') != 'scheduled'
              {owner_clause}
              AND (
                    status != 'checkpoint_paused'
                    OR COALESCE(scheduled_publish_time, 0) != 0
                  )
              {stale_clause}
            """,
            params,
        )
        conn.commit()
        return int(cursor.rowcount or 0)
    finally:
        conn.close()


def get_fb_crossposter_stats(target_page_id: str = "") -> dict:
    """Get summary counts of queue statuses filtered by target_page_id."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        where_sql = ""
        params = []
        if target_page_id and target_page_id.strip():
            where_sql = "WHERE target_page_id = ?"
            params.append(target_page_id.strip())

        rows = conn.execute(f"""
            SELECT status, COUNT(*) as count
            FROM fb_crossposter_queue
            {where_sql}
            GROUP BY status
        """, params).fetchall()

        counts = {
            "total": 0,
            "pending": 0,
            "scheduled": 0,
            "downloading": 0,
            "uploading": 0,
            "verifying": 0,
            "meta_scheduled": 0,
            "processing": 0,
            "retryable": 0,
            "schedule_mismatch": 0,
            "stalled": 0,
            "meta_failed": 0,
            "missing": 0,
            "published": 0,
            "skipped": 0,
            "error": 0
        }
        for row in rows:
            st = row["status"]
            cnt = row["count"]
            if st in counts:
                counts[st] = cnt
            counts["total"] += cnt

        # Next upcoming scheduled item
        next_where = "status IN ('scheduled', 'meta_scheduled') AND scheduled_publish_time > ?"
        next_params = [int(datetime.datetime.now(datetime.timezone.utc).timestamp())]
        if target_page_id and target_page_id.strip():
            next_where += " AND target_page_id = ?"
            next_params.append(target_page_id.strip())

        next_item = conn.execute(f"""
            SELECT id, fb_title, original_title, scheduled_publish_time, target_page_id
            FROM fb_crossposter_queue
            WHERE {next_where}
            ORDER BY scheduled_publish_time ASC
            LIMIT 1
        """, next_params).fetchone()

        counts["next_scheduled"] = dict(next_item) if next_item else None
        return counts
    finally:
        conn.close()


def get_next_queue_items_for_pre_schedule(target_page_id: str, count: int) -> list[dict]:
    """Retrieve the next K items from the queue for pre-scheduling (including previously failed/missing items)."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        _, latest_ts = meta_schedule_window_epochs()
        where_sql = "WHERE status IN ('pending', 'scheduled', 'error', 'failed', 'missing', 'checkpoint_paused') AND (fb_post_id IS NULL OR fb_post_id = '' OR status = 'missing')"
        params: list[object] = []
        if target_page_id and target_page_id.strip():
            where_sql += " AND target_page_id = ?"
            params.append(target_page_id.strip())
        params.extend([now_ts, latest_ts, now_ts, latest_ts, max(1, count)])

        rows = conn.execute(f"""
            SELECT * FROM fb_crossposter_queue
            {where_sql}
            ORDER BY 
                CASE WHEN scheduled_publish_time > ? AND scheduled_publish_time <= ? THEN 0 ELSE 1 END,
                CASE WHEN scheduled_publish_time > ? AND scheduled_publish_time <= ? THEN scheduled_publish_time ELSE 9999999999 END ASC,
                sort_order ASC,
                id ASC
            LIMIT ?
        """, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_fb_queue_items_for_schedule_ahead(days_ahead: int, target_page_id: str = "") -> list[dict]:
    """Retrieve queue items for pre-scheduling based on days_ahead and daily quota."""
    if int(days_ahead) < 1 or int(days_ahead) > META_MAX_SCHEDULE_AHEAD_DAYS:
        raise ValueError(
            f"Số ngày đặt lịch trước phải từ 1 đến {META_MAX_SCHEDULE_AHEAD_DAYS} ngày"
        )
    settings = get_fb_crossposter_settings(target_page_id)
    daily_quota = settings.get("daily_quota", 2)
    count = max(1, int(days_ahead) * int(daily_quota))
    return get_next_queue_items_for_pre_schedule(target_page_id, count)


def reset_fb_crossposter_queue_errors(target_page_id: str = "") -> int:
    """Return retryable errors, missing items, and stale paused checkpoints to the unscheduled queue."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        where_sql = "WHERE (status IN ('error', 'failed', 'missing', 'checkpoint_paused') OR can_resume = 1) AND (fb_post_id IS NULL OR fb_post_id = '' OR status = 'missing')"
        params = []
        if target_page_id and target_page_id.strip():
            where_sql += " AND target_page_id = ?"
            params.append(target_page_id.strip())
        
        cursor = conn.execute(
            f"""
            UPDATE fb_crossposter_queue 
            SET status = 'pending', 
                scheduled_publish_time = 0,
                checkpoint_phase = '', 
                checkpoint_data_json = '{{}}',
                checkpoint_screenshot = '',
                can_resume = 0,
                error_message = '',
                meta_error_message = '',
                meta_state = ''
            {where_sql}
            """,
            params,
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


def fix_fb_queue_schedule_collisions(target_page_id: str = "") -> dict:
    """Detect and automatically resolve schedule slot collisions for one or all Fanpages."""
    target_pid = (target_page_id or "").strip()
    campaigns = []
    if target_pid:
        campaigns = [target_pid]
    else:
        all_camps = list_all_crossposter_campaigns()
        if all_camps:
            campaigns = [c.get("page_id", "") for c in all_camps]
        else:
            campaigns = [""]

    total_recalculated = 0
    for pid in campaigns:
        settings = get_fb_crossposter_settings(pid)
        daily_quota = settings.get("daily_quota", 2)
        schedule_times = settings.get("schedule_times", ["11:30", "19:30"])
        sort_order_mode = settings.get("sort_order_mode", "oldest_first")
        updated = recalculate_fb_queue_schedule(
            daily_quota,
            schedule_times,
            target_page_id=pid,
            sort_order_mode=sort_order_mode,
            timezone_name=str(
                settings.get("publication_timezone") or "Asia/Ho_Chi_Minh"
            ),
        )
        total_recalculated += updated

    return {
        "success": True,
        "recalculated_count": total_recalculated,
        "campaigns_processed": len(campaigns),
    }


def delete_fb_crossposter_campaign(page_id: str) -> bool:
    """Delete a Fanpage campaign from settings and delete all its queue items."""
    if not page_id:
        return False
    target_pid = page_id.strip()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        conn.execute("DELETE FROM fb_crossposter_settings WHERE target_fb_page_id = ?", (target_pid,))
        conn.execute("DELETE FROM fb_crossposter_queue WHERE target_page_id = ?", (target_pid,))
        conn.commit()
        return True
    finally:
        conn.close()




def _decode_json_field(value: str, fallback):
    try:
        decoded = json.loads(value or "")
    except (TypeError, json.JSONDecodeError):
        return fallback
    return decoded if isinstance(decoded, type(fallback)) else fallback


# ==============================================================================
# Video Artifacts
# ==============================================================================

def _decode_video_artifact(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    artifact = dict(row)
    artifact["codecs"] = _decode_json_field(artifact.pop("codecs_json", "{}"), {})
    artifact["metadata"] = _decode_json_field(
        artifact.pop("metadata_json", "{}"), {}
    )
    return artifact


def upsert_video_artifact(
    *,
    video_id: int,
    artifact_type: str,
    path: str,
    content_hash: str,
    status: str,
    mime_type: str = "",
    size_bytes: int = 0,
    duration_seconds: float | None = None,
    width: int | None = None,
    height: int | None = None,
    codecs: dict | None = None,
    metadata: dict | None = None,
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO video_artifacts (
            video_id, artifact_type, path, content_hash, mime_type, size_bytes,
            duration_seconds, width, height, codecs_json, status, metadata_json,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id, artifact_type, content_hash) DO UPDATE SET
            path = excluded.path,
            mime_type = excluded.mime_type,
            size_bytes = excluded.size_bytes,
            duration_seconds = excluded.duration_seconds,
            width = excluded.width,
            height = excluded.height,
            codecs_json = excluded.codecs_json,
            status = excluded.status,
            metadata_json = excluded.metadata_json,
            updated_at = excluded.updated_at
        """,
        (
            video_id,
            artifact_type,
            path,
            content_hash,
            mime_type,
            max(0, int(size_bytes or 0)),
            duration_seconds,
            width,
            height,
            json.dumps(codecs or {}, ensure_ascii=False),
            status,
            json.dumps(metadata or {}, ensure_ascii=False),
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        """
        SELECT * FROM video_artifacts
        WHERE video_id = ? AND artifact_type = ? AND content_hash = ?
        """,
        (video_id, artifact_type, content_hash),
    ).fetchone()
    conn.close()
    return _decode_video_artifact(row)


def get_video_artifact(artifact_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM video_artifacts WHERE id = ?", (artifact_id,)
    ).fetchone()
    conn.close()
    return _decode_video_artifact(row)


def get_latest_video_artifact(
    video_id: int,
    artifact_type: str,
    status: str | None = None,
) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    filters = ["video_id = ?", "artifact_type = ?"]
    params: list = [video_id, artifact_type]
    if status:
        filters.append("status = ?")
        params.append(status)
    try:
        row = conn.execute(
            f"SELECT * FROM video_artifacts WHERE {' AND '.join(filters)} "
            "ORDER BY updated_at DESC, id DESC LIMIT 1",
            params,
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        conn.close()
    return _decode_video_artifact(row)


def list_latest_video_artifacts(
    video_id: int,
    artifact_type_prefixes: tuple[str, ...] | list[str] | None = None,
) -> dict[str, dict]:
    """Return the newest artifact for each type using one database snapshot query."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        filters = ["video_id = ?"]
        params: list = [video_id]
        prefixes = [str(prefix) for prefix in (artifact_type_prefixes or []) if prefix]
        if prefixes:
            filters.append("(" + " OR ".join("artifact_type LIKE ?" for _ in prefixes) + ")")
            params.extend(
                prefix if "%" in prefix else f"{prefix}%" for prefix in prefixes
            )
        rows = conn.execute(
            f"SELECT * FROM video_artifacts WHERE {' AND '.join(filters)} "
            "ORDER BY artifact_type, updated_at DESC, id DESC",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()

    latest: dict[str, dict] = {}
    for row in rows:
        artifact = _decode_video_artifact(row)
        if artifact is not None:
            latest.setdefault(str(artifact.get("artifact_type") or ""), artifact)
    return latest


def list_video_artifacts(
    video_id: int,
    artifact_type: str | None = None,
) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    if artifact_type:
        if artifact_type.endswith("%") or artifact_type.endswith(":"):
            prefix = artifact_type.rstrip("%")
            if not prefix.endswith("%"):
                prefix = f"{prefix}%"
            rows = conn.execute(
                "SELECT * FROM video_artifacts WHERE video_id = ? AND artifact_type LIKE ? ORDER BY id",
                (video_id, prefix),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM video_artifacts WHERE video_id = ? AND artifact_type = ? ORDER BY id",
                (video_id, artifact_type),
            ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM video_artifacts WHERE video_id = ? ORDER BY id",
            (video_id,),
        ).fetchall()
    conn.close()
    return [_decode_video_artifact(row) for row in rows]


def delete_video_artifact(artifact_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    cursor = conn.execute("DELETE FROM video_artifacts WHERE id = ?", (artifact_id,))
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def mark_video_artifact_purged(
    artifact_id: int,
    *,
    expected_path: str,
    reason: str,
    manifest_id: str,
    db_path: str | Path | None = None,
) -> bool:
    """Mark a ready artifact as purged without discarding its audit metadata."""

    now = utc_now()
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT path, status, metadata_json FROM video_artifacts WHERE id = ?",
            (int(artifact_id),),
        ).fetchone()
        if (
            row is None
            or str(row["status"] or "").strip().lower() != "ready"
            or str(row["path"] or "") != str(expected_path or "")
        ):
            conn.rollback()
            return False
        metadata = _decode_json_field(row["metadata_json"], {})
        metadata["cleanup"] = {
            "purged_at": now,
            "reason": str(reason or "retention_policy"),
            "manifest_id": str(manifest_id or ""),
        }
        cursor = conn.execute(
            """
            UPDATE video_artifacts
            SET status = 'purged', metadata_json = ?, updated_at = ?
            WHERE id = ? AND status = 'ready' AND path = ?
            """,
            (
                json.dumps(metadata, ensure_ascii=False),
                now,
                int(artifact_id),
                str(expected_path or ""),
            ),
        )
        conn.commit()
        return cursor.rowcount == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ==============================================================================
# Google Flow projects
# ==============================================================================

def get_flow_project(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM flow_projects WHERE video_id = ?",
        (int(video_id),),
    ).fetchone()
    conn.close()
    return dict(row) if row is not None else None


def upsert_flow_project(video_id: int, project_id: str, project_url: str) -> dict:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO flow_projects (video_id, project_id, project_url, reset_requested)
        VALUES (?, ?, ?, 0)
        ON CONFLICT(video_id) DO UPDATE SET
            project_id = excluded.project_id,
            project_url = excluded.project_url,
            reset_requested = 0
        """,
        (int(video_id), str(project_id or ""), str(project_url or "")),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM flow_projects WHERE video_id = ?",
        (int(video_id),),
    ).fetchone()
    conn.close()
    return dict(row)


def request_new_flow_project(video_id: int) -> dict:
    """Persist a reset request until a new Flow project is created successfully."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO flow_projects (video_id, project_id, project_url, reset_requested)
        VALUES (?, '__reset__', '', 1)
        ON CONFLICT(video_id) DO UPDATE SET reset_requested = 1
        """,
        (int(video_id),),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM flow_projects WHERE video_id = ?",
        (int(video_id),),
    ).fetchone()
    conn.close()
    return dict(row)


def list_video_artifact_paths() -> list[str]:
    conn = sqlite3.connect(str(DB_PATH))
    rows = conn.execute(
        "SELECT DISTINCT path FROM video_artifacts WHERE TRIM(path) != ''"
    ).fetchall()
    conn.close()
    return [str(row[0]) for row in rows if row[0]]


def get_video_ids_with_ready_final_mp4(video_ids: list[int] | set[int]) -> set[int]:
    if not video_ids:
        return set()
    conn = sqlite3.connect(str(DB_PATH))
    placeholders = ",".join("?" for _ in video_ids)
    rows = conn.execute(
        f"SELECT DISTINCT video_id FROM video_artifacts WHERE video_id IN ({placeholders}) AND artifact_type = 'final_mp4' AND status = 'ready'",
        tuple(video_ids),
    ).fetchall()
    conn.close()
    return {int(row[0]) for row in rows}


# ==============================================================================
# YouTube Publish Workflows & Scheduling
# ==============================================================================

PUBLISH_WORKFLOW_MUTABLE_FIELDS = {
    "system_job_id",
    "status",
    "stage",
    "snapshot_json",
    "upload_session_encrypted",
    "upload_offset",
    "youtube_video_id",
    "publication_id",
    "caption_id",
    "scheduled_at",
    "error",
}
PUBLISH_WORKFLOW_REUSABLE_STATUSES = {
    "queued",
    "running",
    "retry_wait",
    "waiting",
    "waiting_for_browser",
    "needs_review",
    "processing",
    "ready_to_schedule",
    "uploaded_private",
    "scheduled",
    "done",
    "published",
    "error",
    "canceled",
}


def _decode_publish_workflow(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    workflow = dict(row)
    workflow["snapshot"] = _decode_json_field(
        workflow.pop("snapshot_json", "{}"), {}
    )
    return workflow


def reserve_youtube_publish_workflow(
    *,
    video_id: int,
    youtube_channel_id: int,
    artifact_id: int,
    snapshot: dict,
    workflow_id: str | None = None,
    system_job_id: str = "",
) -> tuple[dict, bool]:
    now = utc_now()
    if not workflow_id:
        workflow_id = f"yt-pub-{video_id}-{uuid.uuid4().hex[:8]}"
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in PUBLISH_WORKFLOW_REUSABLE_STATUSES)
        existing = conn.execute(
            f"""
            SELECT * FROM youtube_publish_workflows
            WHERE video_id = ? AND youtube_channel_id = ?
              AND status IN ({placeholders})
            ORDER BY created_at DESC LIMIT 1
            """,
            (
                video_id,
                youtube_channel_id,
                *sorted(PUBLISH_WORKFLOW_REUSABLE_STATUSES),
            ),
        ).fetchone()
        if existing is not None:
            conn.execute("COMMIT")
            return _decode_publish_workflow(existing), False
        conn.execute(
            """
            INSERT INTO youtube_publish_workflows (
                id, video_id, youtube_channel_id, artifact_id, system_job_id, status, stage,
                snapshot_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', 'upload', ?, ?, ?)
            """,
            (
                workflow_id,
                video_id,
                youtube_channel_id,
                artifact_id,
                system_job_id,
                json.dumps(snapshot, ensure_ascii=False),
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM youtube_publish_workflows WHERE id = ?",
            (workflow_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return _decode_publish_workflow(row), True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_youtube_publish_workflow(workflow_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM youtube_publish_workflows WHERE id = ?", (workflow_id,)
    ).fetchone()
    conn.close()
    return _decode_publish_workflow(row)


def get_latest_youtube_publish_workflow(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT * FROM youtube_publish_workflows
        WHERE video_id = ? ORDER BY created_at DESC LIMIT 1
        """,
        (video_id,),
    ).fetchone()
    conn.close()
    return _decode_publish_workflow(row)


def get_youtube_publish_workflow_by_job(system_job_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM youtube_publish_workflows WHERE system_job_id = ? ORDER BY created_at DESC LIMIT 1",
        (system_job_id,),
    ).fetchone()
    conn.close()
    return _decode_publish_workflow(row)


def get_youtube_publish_workflow_for_video(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM youtube_publish_workflows WHERE video_id = ? ORDER BY created_at DESC LIMIT 1",
        (video_id,),
    ).fetchone()
    conn.close()
    return _decode_publish_workflow(row)


def get_youtube_publish_workflows_by_job_ids(job_ids: list[str]) -> dict[str, dict]:
    if not job_ids:
        return {}
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    placeholders = ",".join("?" for _ in job_ids)
    rows = conn.execute(
        f"SELECT * FROM youtube_publish_workflows WHERE system_job_id IN ({placeholders})",
        tuple(job_ids),
    ).fetchall()
    conn.close()
    return {
        row["system_job_id"]: _decode_publish_workflow(row)
        for row in rows
        if row["system_job_id"]
    }


def update_youtube_publish_workflow(workflow_id: str, **changes) -> dict | None:
    invalid = set(changes) - PUBLISH_WORKFLOW_MUTABLE_FIELDS
    if invalid:
        raise ValueError(f"Unsupported publish workflow fields: {sorted(invalid)}")
    if not changes:
        return get_youtube_publish_workflow(workflow_id)
    encoded = dict(changes)
    if "snapshot_json" in encoded and not isinstance(encoded["snapshot_json"], str):
        encoded["snapshot_json"] = json.dumps(
            encoded["snapshot_json"], ensure_ascii=False
        )
    encoded["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in encoded)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        f"UPDATE youtube_publish_workflows SET {assignments} WHERE id = ?",
        (*encoded.values(), workflow_id),
    )
    conn.commit()
    conn.close()
    return get_youtube_publish_workflow(workflow_id)


def reserve_channel_schedule(
    *,
    youtube_channel_id: int,
    workflow_id: str,
    scheduled_at: str,
) -> dict | None:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        if existing is not None:
            if existing["status"] == "canceled":
                try:
                    conn.execute(
                        """
                        UPDATE channel_schedule_reservations
                        SET scheduled_at = ?, status = 'reserved', updated_at = ?
                        WHERE workflow_id = ?
                        """,
                        (scheduled_at, now, workflow_id),
                    )
                except sqlite3.IntegrityError:
                    conn.execute("ROLLBACK")
                    return None
                existing = conn.execute(
                    "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
                    (workflow_id,),
                ).fetchone()
            conn.execute("COMMIT")
            return dict(existing)
        try:
            conn.execute(
                """
                INSERT INTO channel_schedule_reservations (
                    youtube_channel_id, workflow_id, scheduled_at, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'reserved', ?, ?)
                """,
                (youtube_channel_id, workflow_id, scheduled_at, now, now),
            )
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            return None
        row = conn.execute(
            "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return dict(row)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def list_channel_schedule_reservations(
    youtube_channel_id: int,
    *,
    statuses: tuple[str, ...] = ("reserved", "scheduled"),
) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    placeholders = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"""
        SELECT r.*, w.video_id, w.status as workflow_status, v.title as video_title
        FROM channel_schedule_reservations r
        LEFT JOIN youtube_publish_workflows w ON r.workflow_id = w.id
        LEFT JOIN videos v ON w.video_id = v.id
        WHERE r.youtube_channel_id = ? AND r.status IN ({placeholders})
        ORDER BY r.scheduled_at ASC
        """,
        (youtube_channel_id, *statuses),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def cleanup_stale_channel_schedule_reservations(
    conn: sqlite3.Connection | None = None,
    youtube_channel_id: int | None = None,
    max_age_seconds: int = 3600,
) -> int:
    """Clean up stale 'reserved' records where the parent workflow/job failed, canceled, or expired."""
    close_after = False
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
        close_after = True
    try:
        now = utc_now()
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        channel_clause = "AND r.youtube_channel_id = ?" if youtube_channel_id is not None else ""
        channel_clause_simple = "AND youtube_channel_id = ?" if youtube_channel_id is not None else ""
        params: list[Any] = [youtube_channel_id] if youtube_channel_id is not None else []

        # 1. Cancel reservations where workflow or job is in error/canceled/failed
        cur = conn.execute(
            f"""
            UPDATE channel_schedule_reservations
            SET status = 'canceled', updated_at = ?
            WHERE status = 'reserved'
              {channel_clause_simple}
              AND workflow_id IN (
                  SELECT w.id FROM youtube_publish_workflows w
                  LEFT JOIN system_jobs j ON w.system_job_id = j.id
                  WHERE w.status IN ('error', 'canceled', 'failed')
                     OR j.status IN ('error', 'cancelled', 'failed')
              )
            """,
            (now, *params),
        )
        cleaned_count = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

        # 2. Cancel reservations where updated_at is older than max_age_seconds and workflow is not actively running
        stale_rows = conn.execute(
            f"""
            SELECT r.workflow_id, r.updated_at, r.created_at, w.status as w_status, j.status as j_status
            FROM channel_schedule_reservations r
            LEFT JOIN youtube_publish_workflows w ON r.workflow_id = w.id
            LEFT JOIN system_jobs j ON w.system_job_id = j.id
            WHERE r.status = 'reserved' {channel_clause}
            """,
            params,
        ).fetchall()
        for row in stale_rows:
            wf_id = row["workflow_id"] if isinstance(row, sqlite3.Row) else row[0]
            upd_str = (row["updated_at"] or row["created_at"]) if isinstance(row, sqlite3.Row) else (row[1] or row[2])
            w_st = str((row["w_status"] if isinstance(row, sqlite3.Row) else row[3]) or "")
            j_st = str((row["j_status"] if isinstance(row, sqlite3.Row) else row[4]) or "")
            is_active = (w_st in ("running", "processing", "browser_upload", "uploading") or j_st in ("running", "processing"))
            if not is_active and upd_str:
                try:
                    upd_dt = datetime.datetime.fromisoformat(str(upd_str).replace("Z", "+00:00"))
                    if upd_dt.tzinfo is None:
                        upd_dt = upd_dt.replace(tzinfo=datetime.timezone.utc)
                    if (now_dt - upd_dt).total_seconds() > max_age_seconds:
                        conn.execute(
                            "UPDATE channel_schedule_reservations SET status = 'canceled', updated_at = ? WHERE workflow_id = ?",
                            (now, wf_id),
                        )
                        cleaned_count += 1
                except Exception:
                    pass
        return cleaned_count
    finally:
        if close_after:
            conn.close()


def get_channel_schedule_reservation(workflow_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
        (workflow_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def update_channel_schedule_reservation(
    workflow_id: str,
    status: str,
) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        UPDATE channel_schedule_reservations
        SET status = ?, updated_at = ? WHERE workflow_id = ?
        """,
        (status, utc_now(), workflow_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
        (workflow_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def has_active_youtube_publish_workflow(channel_db_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH))
    row = conn.execute(
        """
        SELECT 1 FROM youtube_publish_workflows
        WHERE youtube_channel_id = ?
          AND status IN ('queued', 'running', 'retry_wait', 'waiting',
                         'processing', 'ready_to_schedule')
        LIMIT 1
        """,
        (channel_db_id,),
    ).fetchone()
    conn.close()
    return row is not None


def reserve_youtube_publication_slot(
    workflow_id: str,
    now_utc: datetime.datetime | None = None,
) -> str:
    from nexus_engine.services.publication_scheduler import (
        find_next_publication_slot,
        _parse_utc,
    )
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        workflow = conn.execute(
            "SELECT * FROM youtube_publish_workflows WHERE id = ?",
            (workflow_id,),
        ).fetchone()
        if workflow is None:
            raise ValueError(f"Workflow not found: {workflow_id}")
        channel = conn.execute(
            "SELECT * FROM youtube_channels WHERE id = ?",
            (workflow["youtube_channel_id"],),
        ).fetchone()
        if channel is None:
            raise ValueError(f"Channel not found: {workflow['youtube_channel_id']}")

        lead_minutes = int(channel["publication_lead_minutes"] or 120)
        now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=datetime.timezone.utc)
        earliest = now.astimezone(datetime.timezone.utc) + datetime.timedelta(
            minutes=max(1, lead_minutes)
        )
        reservation = conn.execute(
            "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        if reservation is not None and reservation["status"] == "scheduled":
            conn.execute("COMMIT")
            return str(reservation["scheduled_at"])
        if reservation is not None and reservation["status"] == "reserved":
            try:
                reserved_at = datetime.datetime.fromisoformat(
                    str(reservation["scheduled_at"] or "").replace("Z", "+00:00")
                )
                if reserved_at.tzinfo is None:
                    reserved_at = reserved_at.replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                reserved_at = None
            if reserved_at is not None and reserved_at >= earliest:
                conn.execute(
                    "UPDATE youtube_publish_workflows SET scheduled_at = ?, updated_at = ? WHERE id = ?",
                    (reservation["scheduled_at"], utc_now(), workflow_id),
                )
                conn.execute("COMMIT")
                return str(reservation["scheduled_at"])
            conn.execute(
                "UPDATE channel_schedule_reservations SET status = 'canceled', updated_at = ? WHERE workflow_id = ?",
                (utc_now(), workflow_id),
            )

        # Auto-clean any stale or dead reservations for this channel
        cleanup_stale_channel_schedule_reservations(conn, channel["id"])

        res_rows = conn.execute(
            """
            SELECT r.scheduled_at 
            FROM channel_schedule_reservations r
            LEFT JOIN youtube_publish_workflows w ON r.workflow_id = w.id
            LEFT JOIN system_jobs j ON w.system_job_id = j.id
            WHERE r.youtube_channel_id = ? 
              AND r.workflow_id != ? 
              AND r.status IN ('reserved', 'scheduled')
              AND (
                  r.status = 'scheduled'
                  OR (
                      r.status = 'reserved'
                      AND COALESCE(w.status, '') NOT IN ('error', 'canceled', 'failed')
                      AND COALESCE(j.status, '') NOT IN ('error', 'cancelled', 'failed')
                  )
              )
            """,
            (channel["id"], workflow_id),
        ).fetchall()
        pub_rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(scheduled_at, ''), NULLIF(published_at, ''))
            FROM video_publications
            WHERE youtube_channel_id = ?
              AND COALESCE(NULLIF(scheduled_at, ''), NULLIF(published_at, '')) IS NOT NULL
              AND processing_status != 'failed'
            """,
            (channel["id"],),
        ).fetchall()

        occupied_set = set()
        for r in res_rows:
            if r[0]:
                parsed = _parse_utc(r[0])
                if parsed:
                    occupied_set.add(parsed.replace(second=0, microsecond=0).isoformat())
        for r in pub_rows:
            if r[0]:
                parsed = _parse_utc(r[0])
                if parsed:
                    occupied_set.add(parsed.replace(second=0, microsecond=0).isoformat())
        occupied = sorted(occupied_set)

        timezone_name = channel["publication_timezone"] or "Asia/Ho_Chi_Minh"
        try:
            slots = json.loads(channel["publication_slots_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            slots = []
        daily_limit = int(channel["publication_daily_limit"] or 1)

        slot = find_next_publication_slot(
            timezone_name=timezone_name,
            slots=slots,
            daily_limit=daily_limit,
            lead_minutes=lead_minutes,
            occupied_utc=occupied,
            now_utc=now_utc,
        )

        if reservation is None:
            conn.execute(
                """
                INSERT INTO channel_schedule_reservations (
                    youtube_channel_id, workflow_id, scheduled_at, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'reserved', ?, ?)
                """,
                (channel["id"], workflow_id, slot, utc_now(), utc_now()),
            )
        else:
            conn.execute(
                """
                UPDATE channel_schedule_reservations
                SET scheduled_at = ?, status = 'reserved', updated_at = ?
                WHERE workflow_id = ?
                """,
                (slot, utc_now(), workflow_id),
            )
        conn.execute(
            "UPDATE youtube_publish_workflows SET scheduled_at = ?, updated_at = ? WHERE id = ?",
            (slot, utc_now(), workflow_id),
        )
        conn.execute("COMMIT")
        return slot
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_fb_items_for_meta_reconciliation(
    target_page_id: str = "",
    limit: int = 100,
) -> list[dict]:
    """Return Meta-backed items whose remote state can affect local scheduling truth."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        where_sql = """
            WHERE (
                    status IN (
                        'verifying', 'processing', 'retryable', 'meta_scheduled',
                        'schedule_mismatch', 'stalled', 'meta_failed', 'error'
                    )
                    OR (
                        checkpoint_phase = 'CP8_SUBMITTED'
                        AND status NOT IN ('published', 'skipped')
                    )
                    OR (
                        status = 'published'
                        AND (
                            scheduled_publish_time > ?
                            OR COALESCE(meta_verified_at, '') = ''
                        )
                    )
                    OR (
                        status = 'scheduled'
                        AND scheduled_publish_time > 0
                        AND scheduled_publish_time <= ?
                    )
                    OR (
                        status NOT IN ('published', 'skipped')
                        AND (COALESCE(fb_post_id, '') != '' OR COALESCE(upload_video_id, '') != '')
                    )
                  )
        """
        future_horizon_ts = now_ts + (30 * 86400)
        params: list[object] = [now_ts, future_horizon_ts]
        target_pid = (target_page_id or "").strip()
        if target_pid:
            where_sql += " AND target_page_id = ?"
            params.append(target_pid)
        params.append(max(1, min(int(limit), 500)))
        rows = conn.execute(
            f"""
            SELECT * FROM fb_crossposter_queue
            {where_sql}
            ORDER BY
                CASE
                    WHEN status IN ('verifying', 'processing', 'meta_scheduled', 'retryable') THEN 0
                    WHEN status IN ('scheduled', 'schedule_mismatch') THEN 1
                    ELSE 2
                END ASC,
                COALESCE(NULLIF(meta_verified_at, ''), updated_at, created_at) ASC,
                id ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def cancel_youtube_publication_reservation(workflow_id: str) -> dict | None:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        reservation = conn.execute(
            "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        if reservation is not None and reservation["status"] == "reserved":
            conn.execute(
                "UPDATE channel_schedule_reservations SET status = 'canceled', updated_at = ? WHERE workflow_id = ?",
                (now, workflow_id),
            )
            conn.execute(
                "UPDATE youtube_publish_workflows SET scheduled_at = '', updated_at = ? WHERE id = ?",
                (now, workflow_id),
            )
        row = conn.execute(
            "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        conn.execute("COMMIT")
        return dict(row) if row else None
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def complete_youtube_schedule(
    workflow_id: str,
    publication_id: int,
    scheduled_at: str,
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        reservation = conn.execute(
            "SELECT * FROM channel_schedule_reservations WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        if (
            reservation is None
            or reservation["status"] != "reserved"
            or str(reservation["scheduled_at"]) != str(scheduled_at)
        ):
            raise ValueError("Khung giờ đăng không còn thuộc workflow này.")
        conn.execute(
            "UPDATE channel_schedule_reservations SET status = 'scheduled', updated_at = ? WHERE workflow_id = ?",
            (now, workflow_id),
        )
        conn.execute(
            """
            UPDATE video_publications
            SET privacy_status = 'private', processing_status = 'succeeded',
                scheduled_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (scheduled_at, now, publication_id),
        )
        conn.execute(
            """
            UPDATE youtube_publish_workflows
            SET status = 'scheduled', stage = 'scheduled', scheduled_at = ?,
                upload_session_encrypted = '', error = '', updated_at = ?
            WHERE id = ?
            """,
            (scheduled_at, now, workflow_id),
        )
        publication_video = conn.execute(
            "SELECT video_id FROM video_publications WHERE id = ?",
            (publication_id,),
        ).fetchone()
        if publication_video is not None:
            conn.execute(
                "UPDATE videos SET is_published = 1 WHERE id = ?",
                (int(publication_video[0]),),
            )
        row = conn.execute(
            "SELECT * FROM youtube_publish_workflows WHERE id = ?",
            (workflow_id,),
        ).fetchone()
        conn.execute("COMMIT")
        if row is None:
            raise ValueError(f"Workflow not found: {workflow_id}")
        return _decode_publish_workflow(row)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# ==============================================================================
# Video Production State
# ==============================================================================

VIDEO_PRODUCTION_MUTABLE_FIELDS = {
    "production_snapshot_json",
    "render_status",
    "publish_status",
    "current_stage",
    "production_progress",
    "blocking_reason",
    "flow_project_url",
    "flow_scene_count",
    "flow_completed_scenes",
}


def list_orphaned_active_render_videos() -> list[dict]:
    """Return active render states that no longer have a coordinating job."""
    active_render_states = (
        "queued",
        "running",
        "retry_wait",
        "processing",
        "rendering",
        "media_generation",
        "generating",
        "pending",
    )
    placeholders = ", ".join("?" for _ in active_render_states)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT videos.*
            FROM videos
            WHERE render_status IN ({placeholders})
              AND NOT EXISTS (
                  SELECT 1
                  FROM system_jobs
                  WHERE system_jobs.video_id = videos.id
                    AND system_jobs.job_type IN (
                        'flow_media_generation',
                        'muse_media_generation',
                        'video_render'
                    )
                    AND system_jobs.status IN ('queued', 'running', 'retry_wait', 'paused')
              )
            ORDER BY videos.id
            """,
            active_render_states,
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def update_video_production(video_id: int, **changes) -> dict | None:
    invalid = set(changes) - VIDEO_PRODUCTION_MUTABLE_FIELDS
    if invalid:
        raise ValueError(f"Unsupported video production fields: {sorted(invalid)}")
    if not changes:
        return get_video(video_id)
    assignments = ", ".join(f"{field} = ?" for field in changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"UPDATE videos SET {assignments} WHERE id = ?",
        (*changes.values(), video_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


update_video_production_state = update_video_production


def list_completed_audio_video_ids_with_production_snapshot() -> list[int]:
    conn = sqlite3.connect(str(DB_PATH))
    rows = conn.execute(
        """
        SELECT videos.id
        FROM videos
        JOIN audio_tasks ON audio_tasks.video_id = videos.id
        WHERE videos.video_status = ?
          AND audio_tasks.status = 'completed'
          AND TRIM(COALESCE(videos.production_snapshot_json, '')) NOT IN ('', '{}')
        ORDER BY videos.id
        """,
        (VIDEO_STATUS_ACTIVE,),
    ).fetchall()
    conn.close()
    return [int(row[0]) for row in rows]


# ==============================================================================
# Video Publications & Channels Helpers
# ==============================================================================

def get_video_publication(publication_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM video_publications WHERE id = ?", (publication_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def youtube_pinned_comment_job_id(publication_id: int) -> str:
    return f"youtube-pinned-comment-{int(publication_id)}"


def ensure_youtube_pinned_comment_job(
    *,
    publication_id: int,
    run_at: str,
    public_at: str = "",
    scheduled_at: str = "",
    reschedule_existing: bool = False,
) -> tuple[dict, bool]:
    """Atomically create one delayed pinned-comment job per publication."""
    normalized_run_at = str(run_at or "").strip()
    if not normalized_run_at:
        raise ValueError("Thiếu thời điểm chạy job bình luận ghim.")
    job_id = youtube_pinned_comment_job_id(publication_id)
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        publication = conn.execute(
            """
            SELECT publications.*, videos.prompt_version,
                   COALESCE(NULLIF(videos.generated_title, ''), videos.title) AS video_title
            FROM video_publications AS publications
            JOIN videos ON videos.id = publications.video_id
            WHERE publications.id = ?
            """,
            (int(publication_id),),
        ).fetchone()
        if publication is None:
            raise ValueError("Không tìm thấy publication để hẹn bình luận ghim.")

        existing = conn.execute(
            "SELECT * FROM system_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if existing is not None:
            if (
                reschedule_existing
                and existing["status"] in {"queued", "retry_wait"}
                and not str(publication["pinned_comment_id"] or "").strip()
            ):
                try:
                    payload = json.loads(existing["payload_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    payload = {}
                if not str(payload.get("comment_text") or "").strip():
                    payload.update(
                        {
                            "publication_id": int(publication_id),
                            "channel_id": publication["youtube_channel_id"],
                            "youtube_video_id": str(publication["youtube_video_id"] or ""),
                            "public_at": str(public_at or payload.get("public_at") or ""),
                            "scheduled_at": str(scheduled_at or ""),
                            "target_run_at": normalized_run_at,
                        }
                    )
                    conn.execute(
                        """
                        UPDATE system_jobs
                        SET status = 'retry_wait', progress = ?, payload_json = ?,
                            next_retry_at = ?, started_at = '', finished_at = '', updated_at = ?
                        WHERE id = ? AND status IN ('queued', 'retry_wait')
                        """,
                        (
                            "Đang chờ đủ 1 giờ sau khi video Public",
                            json.dumps(payload, ensure_ascii=False),
                            normalized_run_at,
                            now,
                            job_id,
                        ),
                    )
                    existing = conn.execute(
                        "SELECT * FROM system_jobs WHERE id = ?", (job_id,)
                    ).fetchone()
            conn.execute("COMMIT")
            return _decode_system_job(existing), False

        payload = {
            "publication_id": int(publication_id),
            "channel_id": publication["youtube_channel_id"],
            "youtube_video_id": str(publication["youtube_video_id"] or ""),
            "public_at": str(public_at or ""),
            "scheduled_at": str(scheduled_at or ""),
            "target_run_at": normalized_run_at,
            "schedule_rebase_count": 0,
            "comment_text": "",
            "comment_text_hash": "",
        }
        conn.execute(
            """
            INSERT INTO system_jobs (
                id, job_type, status, title, progress, payload_json,
                result_json, error, video_id, prompt_version,
                next_retry_at, created_at, updated_at
            ) VALUES (?, 'youtube_pinned_comment', 'retry_wait', ?, ?, ?, '{}', '', ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                str(publication["video_title"] or publication["youtube_video_id"] or ""),
                "Đang chờ đủ 1 giờ sau khi video Public",
                json.dumps(payload, ensure_ascii=False),
                int(publication["video_id"]),
                str(publication["prompt_version"] or ""),
                normalized_run_at,
                now,
                now,
            ),
        )
        conn.execute(
            """
            UPDATE video_publications
            SET pinned_comment_status = CASE
                    WHEN pinned_comment_status = 'pinned' THEN pinned_comment_status
                    ELSE 'waiting'
                END,
                updated_at = ?
            WHERE id = ?
            """,
            (now, int(publication_id)),
        )
        created = conn.execute(
            "SELECT * FROM system_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        conn.execute("COMMIT")
        return _decode_system_job(created), True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def list_channel_pending_publications(channel_db_id: int) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT publications.*
        FROM video_publications AS publications
        JOIN videos ON videos.id = publications.video_id
        WHERE publications.youtube_channel_id = ?
          AND publications.privacy_status != 'public'
          AND videos.video_status = ?
        ORDER BY publications.id
        """,
        (channel_db_id, VIDEO_STATUS_ACTIVE),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def update_video_publication(publication_id: int, **changes) -> dict | None:
    allowed = {
        "published_url",
        "published_title",
        "published_at",
        "privacy_status",
        "processing_status",
        "scheduled_at",
        "artifact_hash",
        "pinned_comment_status",
        "pinned_comment_id",
        "pinned_comment_posted_at",
        "pinned_comment_pinned_at",
    }
    invalid = set(changes) - allowed
    if invalid:
        raise ValueError(f"Unsupported publication fields: {sorted(invalid)}")
    if not changes:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM video_publications WHERE id = ?", (publication_id,)
        ).fetchone()
        conn.close()
        return dict(row) if row else None
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"UPDATE video_publications SET {assignments} WHERE id = ?",
        (*changes.values(), publication_id),
    )
    publication_video = conn.execute(
        "SELECT video_id FROM video_publications WHERE id = ?",
        (publication_id,),
    ).fetchone()
    if publication_video is not None:
        video_id = int(publication_video[0])
        conn.execute(
            """
            UPDATE videos
            SET is_published = CASE
                WHEN EXISTS (
                    SELECT 1 FROM video_publications
                    WHERE video_id = ?
                      AND (privacy_status IN ('public', 'unlisted') OR (scheduled_at IS NOT NULL AND scheduled_at != ''))
                ) THEN 1
                WHEN is_published = 1 AND EXISTS (
                    SELECT 1 FROM video_publications WHERE video_id = ?
                ) THEN 1
                ELSE 0
            END
            WHERE id = ?
            """,
            (video_id, video_id, video_id),
        )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM video_publications WHERE id = ?", (publication_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


get_youtube_channels = list_youtube_channels


def get_editable_video_job(identifier: int | str) -> dict | None:
    if isinstance(identifier, int) or (isinstance(identifier, str) and identifier.isdigit()):
        vid = get_video(int(identifier))
        if vid:
            return vid
    job = get_system_job(str(identifier))
    if job:
        return job
    return None


def upsert_youtube_channel(
    channel_id: str,
    title: str,
    thumbnail_url: str = "",
    gpm_profile_id: str = "",
    gpm_profile_name: str = "",
    gpm_proxy_info: str = "",
    interaction_mode: str = "gpm_browser",
    auto_heart: int = 1,
    **extra_fields,
) -> dict:
    from nexus_engine.services.secret_store import encrypt_secret

    now = utc_now()
    encrypted_proxy = encrypt_secret(str(gpm_proxy_info or "").strip())
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    existing = conn.execute(
        "SELECT id FROM youtube_channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE youtube_channels SET
                title = ?,
                thumbnail_url = ?,
                gpm_profile_id = ?,
                gpm_profile_name = ?,
                gpm_proxy_info = '',
                gpm_proxy_info_encrypted = ?,
                interaction_mode = ?,
                auto_heart = ?,
                updated_at = ?
            WHERE channel_id = ?
            """,
            (
                title,
                thumbnail_url,
                gpm_profile_id,
                gpm_profile_name,
                encrypted_proxy,
                interaction_mode,
                auto_heart,
                now,
                channel_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO youtube_channels (
                channel_id, title, thumbnail_url, access_token_encrypted,
                refresh_token_encrypted, token_expiry, scope, status,
                gpm_profile_id, gpm_profile_name, gpm_proxy_info,
                gpm_proxy_info_encrypted,
                interaction_mode, auto_heart, created_at, updated_at
            ) VALUES (?, ?, ?, '', '', '', '', 'connected', ?, ?, '', ?, ?, ?, ?, ?)
            """,
            (
                channel_id,
                title,
                thumbnail_url,
                gpm_profile_id,
                gpm_profile_name,
                encrypted_proxy,
                interaction_mode,
                auto_heart,
                now,
                now,
            ),
        )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM youtube_channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    conn.close()
    return _public_youtube_channel(row)


# ==============================================================================
# ComfyUI Profiles
# ==============================================================================

def _decode_comfyui_profile(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    profile = dict(row)
    profile["workflow"] = _decode_json_field(profile.pop("workflow_json", "{}"), {})
    profile["node_mappings"] = _decode_json_field(
        profile.pop("node_mappings_json", "{}"), {}
    )
    return profile


def save_comfyui_workflow_profile(
    *,
    profile_id: str,
    name: str,
    base_url: str,
    workflow: dict,
    node_mappings: dict,
    max_concurrency: int = 1,
    min_width: int = 1024,
    min_height: int = 576,
    timeout_seconds: int = 900,
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO comfyui_workflow_profiles (
            id, name, base_url, workflow_json, node_mappings_json,
            max_concurrency, min_width, min_height, timeout_seconds,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            base_url = excluded.base_url,
            workflow_json = excluded.workflow_json,
            node_mappings_json = excluded.node_mappings_json,
            max_concurrency = excluded.max_concurrency,
            min_width = excluded.min_width,
            min_height = excluded.min_height,
            timeout_seconds = excluded.timeout_seconds,
            updated_at = excluded.updated_at
        """,
        (
            profile_id,
            name,
            base_url,
            json.dumps(workflow, ensure_ascii=False),
            json.dumps(node_mappings, ensure_ascii=False),
            max(1, int(max_concurrency)),
            max(256, int(min_width)),
            max(144, int(min_height)),
            max(30, int(timeout_seconds)),
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM comfyui_workflow_profiles WHERE id = ?", (profile_id,)
    ).fetchone()
    conn.close()
    return _decode_comfyui_profile(row)


def get_comfyui_workflow_profile(profile_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM comfyui_workflow_profiles WHERE id = ?", (profile_id,)
    ).fetchone()
    conn.close()
    return _decode_comfyui_profile(row)


def list_comfyui_workflow_profiles() -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM comfyui_workflow_profiles ORDER BY name COLLATE NOCASE"
    ).fetchall()
    conn.close()
    return [_decode_comfyui_profile(row) for row in rows]


def delete_comfyui_workflow_profile(profile_id: str) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    cursor = conn.execute(
        "DELETE FROM comfyui_workflow_profiles WHERE id = ?", (profile_id,)
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


# ==============================================================================
# CHANNEL TRUST PLANS & ACTIVITY LOGS (TRUST BUILDER)
# ==============================================================================

def _decode_trust_plan(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    data = dict(row)
    data["niche_keywords"] = _decode_json_field(data.get("niche_keywords"), [])
    data["target_channels"] = _decode_json_field(data.get("target_channels"), [])
    data["branding_checklist"] = _decode_json_field(data.get("branding_checklist"), {})
    data["profile_readiness"] = _decode_json_field(data.pop("profile_readiness_json", None), {})
    data["channel_readiness"] = _decode_json_field(data.pop("channel_readiness_json", None), {})
    data["profile_baseline"] = _decode_json_field(data.pop("profile_baseline_json", None), {})
    data["approved_sources"] = _decode_json_field(data.get("approved_sources"), [])
    data["total_videos_watched"] = int(data.get("total_videos_watched") or 0)
    data["total_searches"] = int(data.get("total_searches") or 0)
    data["total_likes"] = int(data.get("total_likes") or 0)
    data["total_comments"] = int(data.get("total_comments") or 0)
    data["total_subscriptions"] = int(data.get("total_subscriptions") or 0)
    data["trust_score_estimated"] = int(data.get("trust_score_estimated") or 0)
    data["legacy_trust_score_estimated"] = int(data.get("legacy_trust_score_estimated") or 0)
    data["profile_readiness_pct"] = int(data.get("profile_readiness_pct") or 0)
    data["channel_readiness_pct"] = int(data.get("channel_readiness_pct") or 0)
    data["requires_review"] = bool(data.get("requires_review"))
    data["reminder_enabled"] = bool(data.get("reminder_enabled"))
    data["daily_watch_target"] = int(5 if data.get("daily_watch_target") is None else data["daily_watch_target"])
    data["daily_search_target"] = int(3 if data.get("daily_search_target") is None else data["daily_search_target"])
    data["daily_like_target"] = int(3 if data.get("daily_like_target") is None else data["daily_like_target"])
    data["daily_comment_target"] = int(0 if data.get("daily_comment_target") is None else data["daily_comment_target"])
    data["daily_subscribe_target"] = int(0 if data.get("daily_subscribe_target") is None else data["daily_subscribe_target"])
    data["min_watch_minutes"] = int(10 if data.get("min_watch_minutes") is None else data["min_watch_minutes"])
    data["schedule_persona"] = str(data.get("schedule_persona") or "circadian_standard")
    return data


def _decode_trust_activity_log(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    data = dict(row)
    data["detail_json"] = _decode_json_field(data.get("detail_json"), {})
    data["duration_seconds"] = float(data.get("duration_seconds") or 0.0)
    data["success"] = bool(data.get("success", 1))
    return data


def list_trust_video_chats(youtube_video_id: str) -> list[dict]:
    """Return Trust-created ChatGPT conversations for one exact YouTube ID."""
    normalized_id = str(youtube_video_id or "").strip()
    if not normalized_id:
        return []
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        '''
        SELECT * FROM trust_video_chats
        WHERE youtube_video_id = ?
        ORDER BY last_used_at DESC, created_at DESC
        ''',
        (normalized_id,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def set_trust_video_chat_if_empty(
    *,
    youtube_video_id: str,
    prompt_version: str,
    chat_url: str,
    linked_video_id: int | None = None,
    context_source: str = "trust_created",
) -> dict:
    """Persist one Trust chat atomically without replacing an existing URL."""
    normalized_id = str(youtube_video_id or "").strip()
    normalized_prompt = str(prompt_version or "").strip()
    normalized_chat = str(chat_url or "").strip().rstrip("/")
    if not normalized_id:
        raise ValueError("Thiếu YouTube Video ID.")
    if not normalized_prompt:
        raise ValueError("Thiếu prompt version cho Trust video chat.")
    if not normalized_chat:
        raise ValueError("Chat URL không được để trống.")
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            '''
            INSERT OR IGNORE INTO trust_video_chats (
                youtube_video_id, prompt_version, chat_url, linked_video_id,
                context_source, created_at, updated_at, last_used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                normalized_id,
                normalized_prompt,
                normalized_chat,
                linked_video_id,
                str(context_source or "trust_created").strip() or "trust_created",
                now,
                now,
                now,
            ),
        )
        conn.execute(
            '''
            UPDATE trust_video_chats
            SET last_used_at = ?,
                updated_at = ?,
                linked_video_id = COALESCE(linked_video_id, ?)
            WHERE youtube_video_id = ? AND prompt_version = ?
            ''',
            (now, now, linked_video_id, normalized_id, normalized_prompt),
        )
        row = conn.execute(
            '''
            SELECT * FROM trust_video_chats
            WHERE youtube_video_id = ? AND prompt_version = ?
            ''',
            (normalized_id, normalized_prompt),
        ).fetchone()
        conn.execute("COMMIT")
        return dict(row)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def create_channel_trust_plan(
    channel_db_id: int,
    niche_keywords: list[str] | None = None,
    target_channels: list[str] | None = None,
    daily_watch_target: int = 5,
    daily_search_target: int = 3,
    daily_like_target: int = 3,
    daily_comment_target: int = 0,
    daily_subscribe_target: int = 0,
    min_watch_minutes: int = 10,
    branding_checklist: dict | None = None,
    approved_sources: list[str] | None = None,
    status: str = "draft",
    warmup_phase: str = "idle",
    schedule_persona: str = "circadian_standard",
) -> dict:
    now = utc_now()
    keywords_json = json.dumps(niche_keywords or [], ensure_ascii=False)
    channels_json = json.dumps(target_channels or [], ensure_ascii=False)
    branding_json = json.dumps(branding_checklist or {}, ensure_ascii=False)
    approved_sources_json = json.dumps(approved_sources or [], ensure_ascii=False)

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    cursor = conn.execute(
        """
        INSERT INTO channel_trust_plans (
            channel_db_id, niche_keywords, target_channels,
            daily_watch_target, daily_search_target, daily_like_target,
            daily_comment_target, daily_subscribe_target, min_watch_minutes,
            branding_checklist, approved_sources, status, warmup_phase, mode,
            schedule_persona, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'automated', ?, ?, ?)
        """,
        (
            channel_db_id, keywords_json, channels_json,
            daily_watch_target, daily_search_target, daily_like_target,
            daily_comment_target, daily_subscribe_target, min_watch_minutes,
            branding_json, approved_sources_json, status, warmup_phase,
            schedule_persona, now, now
        )
    )
    plan_id = cursor.lastrowid
    conn.commit()
    row = conn.execute(
        "SELECT * FROM channel_trust_plans WHERE id = ?", (plan_id,)
    ).fetchone()
    conn.close()
    return _decode_trust_plan(row)


def get_channel_trust_plan(plan_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT p.*, c.channel_id as youtube_channel_ucid, c.title as channel_title, c.thumbnail_url as channel_thumbnail,
               c.gpm_profile_id, c.gpm_profile_name, c.gpm_proxy_info,
               c.publication_timezone
        FROM channel_trust_plans p
        LEFT JOIN youtube_channels c ON p.channel_db_id = c.id
        WHERE p.id = ?
        """,
        (plan_id,)
    ).fetchone()
    conn.close()
    return _decode_trust_plan(row)


def get_channel_trust_plan_by_channel_id(channel_db_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT p.*, c.channel_id as youtube_channel_ucid, c.title as channel_title, c.thumbnail_url as channel_thumbnail,
               c.gpm_profile_id, c.gpm_profile_name, c.gpm_proxy_info,
               c.publication_timezone
        FROM channel_trust_plans p
        LEFT JOIN youtube_channels c ON p.channel_db_id = c.id
        WHERE p.channel_db_id = ?
        """,
        (channel_db_id,)
    ).fetchone()
    conn.close()
    return _decode_trust_plan(row)


def list_channel_trust_plans() -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT p.*, c.channel_id as youtube_channel_ucid, c.title as channel_title, c.thumbnail_url as channel_thumbnail,
               c.gpm_profile_id, c.gpm_profile_name, c.gpm_proxy_info,
               c.publication_timezone
        FROM channel_trust_plans p
        LEFT JOIN youtube_channels c ON p.channel_db_id = c.id
        ORDER BY p.updated_at DESC
        """
    ).fetchall()
    conn.close()
    return [_decode_trust_plan(row) for row in rows]


def update_channel_trust_plan(plan_id: int, **changes) -> dict | None:
    if not changes:
        return get_channel_trust_plan(plan_id)

    valid_fields = {
        "niche_keywords", "target_channels", "warmup_phase", "phase_started_at",
        "daily_watch_target", "daily_search_target", "daily_like_target",
        "daily_comment_target", "daily_subscribe_target", "min_watch_minutes",
        "branding_checklist", "status", "total_videos_watched", "total_searches",
        "total_likes", "total_comments", "total_subscriptions", "trust_score_estimated",
        "error_message", "last_session_at", "last_attempt_at", "next_run_at",
        "legacy_trust_score_estimated", "mode", "requires_review",
        "profile_readiness", "channel_readiness", "profile_readiness_pct",
        "channel_readiness_pct", "readiness_state", "profile_baseline",
        "approved_sources", "reminder_enabled", "reminder_time_local",
        "last_readiness_check_at", "schedule_persona"
    }

    set_clauses = []
    params = []
    for key, value in changes.items():
        if key not in valid_fields:
            continue
        if key in ("niche_keywords", "target_channels") and isinstance(value, list):
            value = json.dumps(value, ensure_ascii=False)
        elif key in {"branding_checklist", "profile_readiness", "channel_readiness", "profile_baseline"} and isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False)
            key = f"{key}_json" if key in {"profile_readiness", "channel_readiness", "profile_baseline"} else key
        elif key == "approved_sources" and isinstance(value, list):
            value = json.dumps(value, ensure_ascii=False)
        set_clauses.append(f"{key} = ?")
        params.append(value)

    if not set_clauses:
        return get_channel_trust_plan(plan_id)

    set_clauses.append("updated_at = ?")
    params.append(utc_now())
    params.append(plan_id)

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"UPDATE channel_trust_plans SET {', '.join(set_clauses)} WHERE id = ?",
        params
    )
    conn.commit()
    row = conn.execute(
        """
        SELECT p.*, c.title as channel_title, c.thumbnail_url as channel_thumbnail,
               c.gpm_profile_id, c.gpm_profile_name, c.gpm_proxy_info,
               c.publication_timezone
        FROM channel_trust_plans p
        LEFT JOIN youtube_channels c ON p.channel_db_id = c.id
        WHERE p.id = ?
        """,
        (plan_id,)
    ).fetchone()
    conn.close()
    return _decode_trust_plan(row)


def delete_channel_trust_plan(plan_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM trust_guided_sessions WHERE plan_id = ?", (plan_id,))
        conn.execute("DELETE FROM trust_activity_log WHERE plan_id = ?", (plan_id,))
        cursor = conn.execute(
            "DELETE FROM channel_trust_plans WHERE id = ?", (plan_id,)
        )
        conn.execute("COMMIT")
        return cursor.rowcount > 0
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def create_trust_activity_log(
    plan_id: int,
    activity_type: str,
    target_url: str = "",
    target_title: str = "",
    duration_seconds: float = 0.0,
    detail_json: dict | None = None,
    success: bool = True,
    error_message: str = "",
    activity_source: str = "system_verified",
) -> dict:
    now = utc_now()
    detail_str = json.dumps(detail_json or {}, ensure_ascii=False)

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    cursor = conn.execute(
        """
        INSERT INTO trust_activity_log (
            plan_id, activity_type, target_url, target_title,
            duration_seconds, detail_json, success, error_message,
            activity_source, executed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            plan_id, activity_type, target_url, target_title,
            duration_seconds, detail_str, 1 if success else 0, error_message,
            activity_source, now
        )
    )
    log_id = cursor.lastrowid
    conn.commit()
    row = conn.execute(
        "SELECT * FROM trust_activity_log WHERE id = ?", (log_id,)
    ).fetchone()
    conn.close()
    return _decode_trust_activity_log(row)


def list_trust_activity_logs(
    plan_id: int,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT * FROM trust_activity_log
        WHERE plan_id = ?
        ORDER BY executed_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (plan_id, limit, offset)
    ).fetchall()
    conn.close()
    return [_decode_trust_activity_log(row) for row in rows]


GUIDED_SESSION_STATUSES = {"ready", "in_progress", "completed", "abandoned"}


def _decode_guided_session(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    data = dict(row)
    data["agenda"] = _decode_json_field(data.pop("agenda_json", None), {})
    data["checklist"] = _decode_json_field(data.pop("checklist_json", None), {})
    return data


def create_trust_guided_session(plan_id: int, agenda: dict) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT * FROM trust_guided_sessions
            WHERE plan_id = ? AND status IN ('ready', 'in_progress')
            ORDER BY created_at ASC LIMIT 1
            """,
            (plan_id,),
        ).fetchone()
        if existing:
            conn.execute("COMMIT")
            return _decode_guided_session(existing)
        cursor = conn.execute(
            """
            INSERT INTO trust_guided_sessions (
                plan_id, status, agenda_json, checklist_json, notes,
                started_at, completed_at, created_at, updated_at
            ) VALUES (?, 'ready', ?, '{}', '', '', '', ?, ?)
            """,
            (plan_id, json.dumps(agenda, ensure_ascii=False), now, now),
        )
        session_id = int(cursor.lastrowid)
        row = conn.execute(
            "SELECT * FROM trust_guided_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        conn.execute("COMMIT")
        return _decode_guided_session(row)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_trust_guided_session(session_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM trust_guided_sessions WHERE id = ?", (session_id,)
    ).fetchone()
    conn.close()
    return _decode_guided_session(row)


def list_trust_guided_sessions(
    plan_id: int,
    *,
    limit: int = 30,
    offset: int = 0,
) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT * FROM trust_guided_sessions
        WHERE plan_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (plan_id, max(1, min(int(limit), 200)), max(0, int(offset))),
    ).fetchall()
    conn.close()
    return [_decode_guided_session(row) for row in rows]


def update_trust_guided_session(session_id: int, **changes) -> dict | None:
    valid_fields = {"status", "checklist", "notes", "started_at", "completed_at"}
    invalid = set(changes) - valid_fields
    if invalid:
        raise ValueError(f"Unsupported guided session fields: {sorted(invalid)}")
    if "status" in changes and changes["status"] not in GUIDED_SESSION_STATUSES:
        raise ValueError("Trạng thái guided session không hợp lệ.")
    if "checklist" in changes:
        changes["checklist_json"] = json.dumps(changes.pop("checklist") or {}, ensure_ascii=False)
    if not changes:
        return get_trust_guided_session(session_id)
    changes["updated_at"] = utc_now()
    assignments = ", ".join(f"{field} = ?" for field in changes)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        f"UPDATE trust_guided_sessions SET {assignments} WHERE id = ?",
        (*changes.values(), session_id),
    )
    conn.commit()
    conn.close()
    return get_trust_guided_session(session_id)


def get_trust_activity_stats(
    plan_id: int,
    *,
    start_at: str = "",
    end_at: str = "",
) -> dict:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    filters = ["plan_id = ?", "success = 1"]
    params: list = [plan_id]
    if start_at:
        filters.append("executed_at >= ?")
        params.append(start_at)
    if end_at:
        filters.append("executed_at < ?")
        params.append(end_at)
    where_clause = " AND ".join(filters)
    
    # Total counts by activity_type
    counts_rows = conn.execute(
        """
        SELECT activity_type, COUNT(*) as count, SUM(duration_seconds) as total_duration
        FROM trust_activity_log
        WHERE {where_clause}
        GROUP BY activity_type
        """.format(where_clause=where_clause),
        params,
    ).fetchall()
    
    # Total distinct active days
    days_row = conn.execute(
        """
        SELECT COUNT(DISTINCT substr(executed_at, 1, 10)) as active_days
        FROM trust_activity_log
        WHERE {where_clause}
        """.format(where_clause=where_clause),
        params,
    ).fetchone()
    
    conn.close()

    stats = {
        "watch_count": 0,
        "search_count": 0,
        "like_count": 0,
        "comment_count": 0,
        "subscribe_count": 0,
        "total_watch_seconds": 0.0,
        "active_days": int(days_row["active_days"]) if days_row else 0,
    }
    for row in counts_rows:
        atype = str(row["activity_type"]).lower()
        count = int(row["count"] or 0)
        dur = float(row["total_duration"] or 0.0)
        if atype == "watch":
            stats["watch_count"] = count
            stats["total_watch_seconds"] = dur
        elif atype == "search":
            stats["search_count"] = count
        elif atype == "like":
            stats["like_count"] = count
        elif atype == "comment":
            stats["comment_count"] = count
        elif atype == "subscribe":
            stats["subscribe_count"] = count

    return stats


def get_trust_daily_activity_stats(
    plan_id: int,
    timezone_name: str,
    *,
    now_utc: datetime.datetime | None = None,
) -> dict:
    clean_timezone = str(timezone_name or "Asia/Ho_Chi_Minh").strip()
    try:
        timezone = ZoneInfo(clean_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        timezone = ZoneInfo("Asia/Ho_Chi_Minh")
    current_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=datetime.timezone.utc)
    local_day = current_utc.astimezone(timezone).date()
    local_start = datetime.datetime.combine(local_day, datetime.time.min, tzinfo=timezone)
    local_end = local_start + datetime.timedelta(days=1)
    return get_trust_activity_stats(
        plan_id,
        start_at=local_start.astimezone(datetime.timezone.utc).isoformat(),
        end_at=local_end.astimezone(datetime.timezone.utc).isoformat(),
    )


# ---------------------------------------------------------------------------
# Trust Safety Shield & Blacklist Engine
# ---------------------------------------------------------------------------


def normalize_safety_key(text: str) -> str:
    unquoted = urllib.parse.unquote(str(text or ""))
    return re.sub(r"[\s\W_]+", "", unquoted).casefold()


def strip_safety_diacritics(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text)
    stripped = "".join(c for c in nfd if unicodedata.category(c) != "Mn")
    return stripped.replace("đ", "d").replace("Đ", "d")


def create_safety_blacklist_entry(
    entry_type: str,
    entry_value: str,
    reason: str = "",
    is_custom: int = 1,
    is_enabled: int = 1,
) -> dict:
    clean_type = str(entry_type or "channel").strip().lower()
    clean_val = str(entry_value or "").strip()
    if not clean_val:
        raise ValueError("Giá trị quy tắc chặn không được để trống.")
    norm_val = normalize_safety_key(clean_val)
    if not norm_val:
        norm_val = clean_val.casefold()
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    cursor = conn.execute(
        """
        INSERT INTO trust_safety_blacklist (
            entry_type, entry_value, normalized_value, reason, is_custom, is_enabled, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(entry_type, normalized_value) DO UPDATE SET
            entry_value = excluded.entry_value,
            reason = excluded.reason,
            is_enabled = excluded.is_enabled,
            updated_at = excluded.updated_at
        """,
        (clean_type, clean_val, norm_val, reason.strip(), is_custom, is_enabled, now, now),
    )
    entry_id = cursor.lastrowid
    conn.commit()
    row = conn.execute(
        "SELECT * FROM trust_safety_blacklist WHERE id = ?", (entry_id,)
    ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT * FROM trust_safety_blacklist WHERE entry_type = ? AND normalized_value = ?",
            (clean_type, norm_val),
        ).fetchone()
    conn.close()
    return dict(row) if row else {}


def upsert_safety_blacklist_bulk(entries: list[dict]) -> int:
    if not entries:
        return 0
    now = utc_now()
    count = 0
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for item in entries:
            etype = str(item.get("entry_type") or "channel").strip().lower()
            eval_val = str(item.get("entry_value") or "").strip()
            if not eval_val:
                continue
            norm_val = normalize_safety_key(eval_val) or eval_val.casefold()
            reason = str(item.get("reason") or "").strip()
            is_custom = int(item.get("is_custom") or 0)
            is_enabled = 1 if item.get("is_enabled", True) else 0
            conn.execute(
                """
                INSERT INTO trust_safety_blacklist (
                    entry_type, entry_value, normalized_value, reason, is_custom, is_enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entry_type, normalized_value) DO UPDATE SET
                    entry_value = excluded.entry_value,
                    reason = CASE WHEN excluded.reason != '' THEN excluded.reason ELSE trust_safety_blacklist.reason END,
                    updated_at = excluded.updated_at
                """,
                (etype, eval_val, norm_val, reason, is_custom, is_enabled, now, now),
            )
            count += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return count


def list_safety_blacklist_entries(
    entry_type: str = "",
    search: str = "",
    is_custom: int | None = None,
    enabled_only: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    filters = []
    params: list = []
    if entry_type:
        filters.append("entry_type = ?")
        params.append(entry_type)
    if is_custom is not None:
        filters.append("is_custom = ?")
        params.append(is_custom)
    if enabled_only:
        filters.append("is_enabled = 1")
    if search:
        s_norm = f"%{search.strip().lower()}%"
        filters.append("(entry_value LIKE ? OR normalized_value LIKE ? OR reason LIKE ?)")
        params.extend([s_norm, s_norm, s_norm])
    where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
    rows = conn.execute(
        f"""
        SELECT * FROM trust_safety_blacklist
        {where_sql}
        ORDER BY is_custom DESC, updated_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        params + [limit, offset],
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_safety_blacklist_entry(entry_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM trust_safety_blacklist WHERE id = ?", (entry_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def update_safety_blacklist_entry(entry_id: int, **changes) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    set_clauses = []
    params = []
    if "is_enabled" in changes:
        set_clauses.append("is_enabled = ?")
        params.append(1 if changes["is_enabled"] else 0)
    if "reason" in changes:
        set_clauses.append("reason = ?")
        params.append(str(changes["reason"]).strip())
    if not set_clauses:
        conn.close()
        return get_safety_blacklist_entry(entry_id)
    set_clauses.append("updated_at = ?")
    params.append(utc_now())
    params.append(entry_id)
    conn.execute(
        f"UPDATE trust_safety_blacklist SET {', '.join(set_clauses)} WHERE id = ?",
        params,
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM trust_safety_blacklist WHERE id = ?", (entry_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_safety_blacklist_entry(entry_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    cursor = conn.execute("DELETE FROM trust_safety_blacklist WHERE id = ?", (entry_id,))
    conn.commit()
    deleted = cursor.rowcount > 0
    conn.close()
    return deleted


def get_safety_config() -> dict:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT key, value FROM trust_safety_config").fetchall()
    conn.close()
    config = {
        "shield_enabled": True,
        "remote_sync_url": "",
        "last_synced_at": "",
        "auto_sync_interval_hours": 24,
    }
    for r in rows:
        k = r["key"]
        v = r["value"]
        if k == "shield_enabled":
            config["shield_enabled"] = v.lower() in {"1", "true", "yes"}
        elif k == "remote_sync_url":
            config["remote_sync_url"] = v
        elif k == "last_synced_at":
            config["last_synced_at"] = v
        elif k == "auto_sync_interval_hours":
            try:
                config["auto_sync_interval_hours"] = int(v)
            except ValueError:
                pass
    config["sync_mode"] = (
        "remote" if str(config.get("remote_sync_url") or "").strip() else "local_only"
    )
    return config


def update_safety_config(**kwargs) -> dict:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    now = utc_now()
    for k, v in kwargs.items():
        val_str = str(v)
        if isinstance(v, bool):
            val_str = "1" if v else "0"
        conn.execute(
            """
            INSERT INTO trust_safety_config (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (k, val_str, now),
        )
    conn.commit()
    conn.close()
    return get_safety_config()


def get_all_active_safety_rules() -> dict[str, list[dict]]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM trust_safety_blacklist WHERE is_enabled = 1"
    ).fetchall()
    conn.close()
    result = {"channels": [], "keywords": [], "regex_patterns": []}
    for r in rows:
        d = dict(r)
        etype = str(d.get("entry_type") or "").lower()
        if etype == "channel":
            result["channels"].append(d)
        elif etype == "keyword":
            result["keywords"].append(d)
        elif etype in {"regex_pattern", "regex"}:
            result["regex_patterns"].append(d)
    return result


def _decode_competitor_rule(row: sqlite3.Row | dict | None) -> dict | None:
    if row is None:
        return None
    result = dict(row)
    try:
        windows = json.loads(result.get("manual_windows_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        windows = []
    result["manual_windows"] = windows if isinstance(windows, list) else []
    result.pop("manual_windows_json", None)
    result["baseline_complete"] = bool(result.get("baseline_complete"))
    return result


def upsert_competitor_channel(
    *,
    channel_id: str,
    canonical_url: str,
    handle: str = "",
    title: str = "",
    thumbnail_url: str = "",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO competitor_channels (
            channel_id, canonical_url, handle, title, thumbnail_url,
            last_resolved_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(channel_id) DO UPDATE SET
            canonical_url = excluded.canonical_url,
            handle = CASE WHEN excluded.handle != '' THEN excluded.handle ELSE competitor_channels.handle END,
            title = CASE WHEN excluded.title != '' THEN excluded.title ELSE competitor_channels.title END,
            thumbnail_url = CASE WHEN excluded.thumbnail_url != '' THEN excluded.thumbnail_url ELSE competitor_channels.thumbnail_url END,
            last_resolved_at = excluded.last_resolved_at,
            updated_at = excluded.updated_at
        """,
        (
            channel_id,
            canonical_url,
            handle,
            title,
            thumbnail_url,
            now,
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM competitor_channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    conn.close()
    return dict(row)


def get_competitor_channel(competitor_channel_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM competitor_channels WHERE id = ?", (competitor_channel_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def create_competitor_watch_rule(
    *,
    competitor_channel_id: int,
    prompt_version: str,
    target_youtube_channel_id: int,
    status: str = "paused",
    publication_mode: str = "inherit",
    window_mode: str = "learned",
    guest_voice_pool: str = "",
    manual_windows: list[dict] | None = None,
    content_format: str = "long",
    dispatch_mode: str = "production",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute(
            """
            INSERT INTO competitor_watch_rules (
                competitor_channel_id, prompt_version, target_youtube_channel_id,
                status, publication_mode, window_mode, guest_voice_pool,
                manual_windows_json, content_format, dispatch_mode,
                next_scan_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                competitor_channel_id,
                prompt_version,
                target_youtube_channel_id,
                status,
                publication_mode,
                window_mode,
                guest_voice_pool,
                json.dumps(manual_windows or [], ensure_ascii=False),
                content_format,
                dispatch_mode,
                now if status == "enabled" else "",
                now,
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM competitor_watch_rules WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return _decode_competitor_rule(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _competitor_rule_select() -> str:
    return """
        SELECT r.*, c.channel_id AS competitor_youtube_channel_id,
               c.canonical_url AS competitor_url, c.handle AS competitor_handle,
               c.title AS competitor_title, c.thumbnail_url AS competitor_thumbnail_url,
               y.channel_id AS target_channel_id, y.title AS target_channel_title,
               y.gpm_profile_id AS target_gpm_profile_id,
               y.publication_timezone AS target_publication_timezone,
               CASE WHEN COALESCE(y.gpm_proxy_info_encrypted, '') != ''
                          OR COALESCE(y.gpm_proxy_info, '') != ''
                    THEN 1 ELSE 0 END AS target_proxy_configured
        FROM competitor_watch_rules r
        JOIN competitor_channels c ON c.id = r.competitor_channel_id
        JOIN youtube_channels y ON y.id = r.target_youtube_channel_id
    """


def get_competitor_watch_rule(rule_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        _competitor_rule_select() + " WHERE r.id = ?", (rule_id,)
    ).fetchone()
    conn.close()
    return _decode_competitor_rule(row)


def list_competitor_watch_rules(*, status: str = "") -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    params: tuple = ()
    where = ""
    if status:
        where = " WHERE r.status = ?"
        params = (status,)
    rows = conn.execute(
        _competitor_rule_select() + where + " ORDER BY r.created_at DESC, r.id DESC",
        params,
    ).fetchall()
    conn.close()
    return [_decode_competitor_rule(row) for row in rows]


def list_due_competitor_watch_rules(now: str, *, limit: int = 20) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        _competitor_rule_select()
        + " WHERE r.status = 'enabled' AND (r.next_scan_at = '' OR r.next_scan_at <= ?)"
        + " ORDER BY r.next_scan_at, r.id LIMIT ?",
        (now, max(1, int(limit))),
    ).fetchall()
    conn.close()
    return [_decode_competitor_rule(row) for row in rows]


def update_competitor_watch_rule(rule_id: int, **changes) -> dict | None:
    allowed = {
        "status",
        "publication_mode",
        "window_mode",
        "guest_voice_pool",
        "baseline_complete",
        "baseline_video_count",
        "last_scan_at",
        "last_success_at",
        "next_scan_at",
        "error_count",
        "last_error",
        "scan_strategy",
        "last_scan_source",
        "rss_failure_count",
        "rss_retry_after",
        "fallback_failure_count",
        "last_fallback_at",
        "content_format",
        "dispatch_mode",
    }
    assignments: list[str] = []
    values: list = []
    for key, value in changes.items():
        if key == "manual_windows":
            assignments.append("manual_windows_json = ?")
            values.append(json.dumps(value or [], ensure_ascii=False))
        elif key in allowed:
            assignments.append(f"{key} = ?")
            if key == "baseline_complete":
                value = 1 if value else 0
            values.append(value)
    if not assignments:
        return get_competitor_watch_rule(rule_id)
    assignments.append("updated_at = ?")
    values.extend([utc_now(), rule_id])
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute(
        f"UPDATE competitor_watch_rules SET {', '.join(assignments)} WHERE id = ?",
        values,
    )
    conn.commit()
    conn.close()
    return get_competitor_watch_rule(rule_id)


def delete_competitor_watch_rule(rule_id: int) -> bool:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute("PRAGMA foreign_keys = ON")
    cursor = conn.execute("DELETE FROM competitor_watch_rules WHERE id = ?", (rule_id,))
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def delete_competitor_rules_for_prompt(prompt_version: str) -> int:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.execute("PRAGMA foreign_keys = ON")
    cursor = conn.execute(
        "DELETE FROM competitor_watch_rules WHERE prompt_version = ?", (prompt_version,)
    )
    conn.commit()
    conn.close()
    return cursor.rowcount


def upsert_competitor_source_video(
    *,
    competitor_channel_id: int,
    youtube_video_id: str,
    url: str,
    title: str,
    published_at: str,
    is_baseline: bool,
    content_type: str = "unknown",
    duration_seconds: int = 0,
    eligibility_status: str = "metadata_pending",
    exclusion_reason: str = "",
    discovery_source: str = "",
    published_at_confidence: str = "unknown",
    metadata_checked_at: str = "",
    metadata: dict | None = None,
) -> tuple[dict, bool]:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO competitor_source_videos (
                competitor_channel_id, youtube_video_id, url, title, published_at,
                discovered_at, is_baseline, content_type, duration_seconds,
                eligibility_status, exclusion_reason, discovery_source,
                published_at_confidence, metadata_checked_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                competitor_channel_id,
                youtube_video_id,
                url,
                title,
                published_at,
                now,
                1 if is_baseline else 0,
                content_type,
                max(0, int(duration_seconds or 0)),
                eligibility_status,
                exclusion_reason,
                discovery_source,
                published_at_confidence,
                metadata_checked_at or now,
                json.dumps(metadata or {}, ensure_ascii=False),
            ),
        )
        created = cursor.rowcount > 0
        if not created:
            conn.execute(
                """
                UPDATE competitor_source_videos
                SET url = CASE WHEN ? != '' THEN ? ELSE url END,
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    published_at = CASE WHEN ? != '' THEN ? ELSE published_at END,
                    is_baseline = CASE WHEN is_baseline = 1 OR ? = 1 THEN 1 ELSE 0 END,
                    content_type = ?, duration_seconds = ?, eligibility_status = ?,
                    exclusion_reason = ?, discovery_source = ?,
                    published_at_confidence = ?, metadata_checked_at = ?, metadata_json = ?
                WHERE competitor_channel_id = ? AND youtube_video_id = ?
                """,
                (
                    url,
                    url,
                    title,
                    title,
                    published_at,
                    published_at,
                    1 if is_baseline else 0,
                    content_type,
                    max(0, int(duration_seconds or 0)),
                    eligibility_status,
                    exclusion_reason,
                    discovery_source,
                    published_at_confidence,
                    metadata_checked_at or now,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    competitor_channel_id,
                    youtube_video_id,
                ),
            )
        row = conn.execute(
            """
            SELECT * FROM competitor_source_videos
            WHERE competitor_channel_id = ? AND youtube_video_id = ?
            """,
            (competitor_channel_id, youtube_video_id),
        ).fetchone()
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    result = dict(row)
    try:
        result["metadata"] = json.loads(result.pop("metadata_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        result["metadata"] = {}
    return result, created


def list_competitor_source_videos(
    competitor_channel_id: int, *, limit: int = 50
) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT * FROM competitor_source_videos
        WHERE competitor_channel_id = ?
        ORDER BY published_at DESC, id DESC LIMIT ?
        """,
        (competitor_channel_id, max(1, int(limit))),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_competitor_source_video(source_video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM competitor_source_videos WHERE id = ?",
        (source_video_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    result = dict(row)
    try:
        result["voice_profile"] = json.loads(result.get("voice_profile_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        result["voice_profile"] = {}
    return result


def update_competitor_source_voice_profile(
    source_video_id: int,
    *,
    status: str,
    profile: dict,
    version: str,
) -> dict | None:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        UPDATE competitor_source_videos
        SET voice_profile_status = ?, voice_profile_json = ?,
            voice_profile_version = ?, voice_profile_updated_at = ?
        WHERE id = ?
        """,
        (
            str(status or "not_analyzed"),
            json.dumps(profile or {}, ensure_ascii=False),
            str(version or ""),
            now,
            source_video_id,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM competitor_source_videos WHERE id = ?", (source_video_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def reserve_competitor_dispatch(
    *, source_video_id: int, watch_rule_id: int, prompt_version: str
) -> tuple[dict, bool]:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO competitor_dispatches (
                source_video_id, watch_rule_id, prompt_version, status, created_at, updated_at
            ) VALUES (?, ?, ?, 'reserved', ?, ?)
            """,
            (source_video_id, watch_rule_id, prompt_version, now, now),
        )
        created = cursor.rowcount > 0
        row = conn.execute(
            """
            SELECT * FROM competitor_dispatches
            WHERE source_video_id = ? AND prompt_version = ?
            """,
            (source_video_id, prompt_version),
        ).fetchone()
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return dict(row), created


def get_competitor_dispatch(source_video_id: int, prompt_version: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT * FROM competitor_dispatches
        WHERE source_video_id = ? AND prompt_version = ?
        """,
        (source_video_id, prompt_version),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def update_competitor_dispatch(dispatch_id: int, **changes) -> dict | None:
    allowed = {"system_job_id", "video_id", "status", "error"}
    assignments: list[str] = []
    values: list = []
    for key, value in changes.items():
        if key in allowed:
            assignments.append(f"{key} = ?")
            values.append(value)
    if not assignments:
        return None
    assignments.append("updated_at = ?")
    values.extend([utc_now(), dispatch_id])
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"UPDATE competitor_dispatches SET {', '.join(assignments)} WHERE id = ?",
        values,
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM competitor_dispatches WHERE id = ?", (dispatch_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_competitor_dispatch_for_job(system_job_id: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM competitor_dispatches WHERE system_job_id = ?", (system_job_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_competitor_dispatch_for_video(video_id: int) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT d.*, s.youtube_video_id, s.url AS source_url,
               s.title AS source_title, s.duration_seconds,
               s.voice_profile_status, s.voice_profile_json,
               s.voice_profile_version, s.voice_profile_updated_at,
               r.guest_voice_pool, r.target_youtube_channel_id
        FROM competitor_dispatches d
        JOIN competitor_source_videos s ON s.id = d.source_video_id
        JOIN competitor_watch_rules r ON r.id = d.watch_rule_id
        WHERE d.video_id = ?
        ORDER BY d.id DESC LIMIT 1
        """,
        (video_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    result = dict(row)
    try:
        result["voice_profile"] = json.loads(result.get("voice_profile_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        result["voice_profile"] = {}
    return result


def reconcile_competitor_dispatches_from_jobs() -> int:
    """Repair stale active dispatches without reviving terminal work."""
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    repaired = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT d.id, j.status AS job_status, j.error AS job_error
            FROM competitor_dispatches d
            JOIN system_jobs j ON j.id = d.system_job_id
            WHERE d.status IN ('reserved', 'queued', 'processing')
              AND j.status IN ('error', 'failed', 'canceled', 'paused')
            """
        ).fetchall()
        for row in rows:
            dispatch_status = (
                "error"
                if str(row["job_status"] or "") in {"error", "failed"}
                else "needs_attention"
            )
            conn.execute(
                """
                UPDATE competitor_dispatches
                SET status = ?, error = ?, updated_at = ?
                WHERE id = ? AND status IN ('reserved', 'queued', 'processing')
                """,
                (
                    dispatch_status,
                    str(row["job_error"] or ""),
                    now,
                    int(row["id"]),
                ),
            )
            repaired += 1
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return repaired


def list_competitor_dispatches(*, rule_id: int | None = None, limit: int = 100) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    where = " WHERE d.watch_rule_id = ?" if rule_id is not None else ""
    params: list = [rule_id] if rule_id is not None else []
    params.append(max(1, int(limit)))
    rows = conn.execute(
        """
        SELECT d.*, s.youtube_video_id, s.url AS source_url, s.title AS source_title,
               s.published_at, r.publication_mode, c.title AS competitor_title,
               y.publication_timezone AS target_publication_timezone
        FROM competitor_dispatches d
        JOIN competitor_source_videos s ON s.id = d.source_video_id
        JOIN competitor_watch_rules r ON r.id = d.watch_rule_id
        JOIN competitor_channels c ON c.id = r.competitor_channel_id
        JOIN youtube_channels y ON y.id = r.target_youtube_channel_id
        """
        + where
        + " ORDER BY d.created_at DESC, d.id DESC LIMIT ?",
        params,
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def upsert_video_cast_assignment(
    *,
    video_id: int,
    role_key: str,
    speaker_key: str,
    speaker_name: str,
    voice_id: str,
    confidence: float,
    match_score: float,
    source: str,
    manifest: dict,
    casting_version: int = 2,
    manifest_hash: str = "",
    approval_status: str = "auto",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO video_cast_assignments (
            video_id, role_key, speaker_key, speaker_name, voice_id,
            confidence, match_score, source, manifest_json, casting_version,
            manifest_hash, approval_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id, speaker_key) DO UPDATE SET
            role_key = excluded.role_key,
            speaker_name = excluded.speaker_name,
            voice_id = excluded.voice_id,
            confidence = excluded.confidence,
            match_score = excluded.match_score,
            source = excluded.source,
            manifest_json = excluded.manifest_json,
            casting_version = excluded.casting_version,
            manifest_hash = excluded.manifest_hash,
            approval_status = excluded.approval_status,
            updated_at = excluded.updated_at
        """,
        (
            video_id,
            role_key,
            speaker_key,
            speaker_name,
            voice_id,
            float(confidence),
            float(match_score),
            source,
            json.dumps(manifest or {}, ensure_ascii=False),
            max(1, int(casting_version or 1)),
            str(manifest_hash or ""),
            str(approval_status or "auto"),
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM video_cast_assignments WHERE video_id = ? AND speaker_key = ?",
        (video_id, speaker_key),
    ).fetchone()
    conn.close()
    return dict(row)


def approve_radar_casting(
    *,
    video_id: int,
    system_job_id: str,
    assignments: list[dict],
    production_snapshot: dict,
) -> dict:
    """Atomically persist manual casting and resume the same paused Radar job."""
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT * FROM system_jobs WHERE id = ? AND video_id = ?",
            (system_job_id, video_id),
        ).fetchone()
        if job is None or job["job_type"] != "video_generation":
            raise ValueError("Không tìm thấy job Radar gốc của video.")
        if job["status"] != "paused":
            raise ValueError("Job Radar không còn ở trạng thái chờ duyệt casting.")
        try:
            job_result = json.loads(job["result_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            job_result = {}
        if job_result.get("attention_required") != "auto_cast":
            raise ValueError("Job không tạm dừng vì casting.")

        conn.execute("DELETE FROM video_cast_assignments WHERE video_id = ?", (video_id,))
        for assignment in assignments:
            conn.execute(
                """
                INSERT INTO video_cast_assignments (
                    video_id, role_key, speaker_key, speaker_name, voice_id,
                    confidence, match_score, source, manifest_json,
                    casting_version, manifest_hash, approval_status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    assignment["role_key"],
                    assignment["speaker_key"],
                    assignment.get("speaker_name", ""),
                    assignment["voice_id"],
                    float(assignment.get("confidence") or 0),
                    float(assignment.get("match_score") or 0),
                    assignment.get("source", "manual_override"),
                    json.dumps(assignment, ensure_ascii=False),
                    max(1, int(assignment.get("casting_version") or 2)),
                    str(assignment.get("manifest_hash") or ""),
                    str(assignment.get("approval_status") or "approved"),
                    now,
                    now,
                ),
            )
        conn.execute(
            "UPDATE videos SET production_snapshot_json = ? WHERE id = ?",
            (json.dumps(production_snapshot, ensure_ascii=False), video_id),
        )
        conn.execute(
            """
            UPDATE system_jobs
            SET status = 'queued', progress = ?, result_json = '{}', error = '',
                next_retry_at = '', started_at = '', finished_at = '', updated_at = ?
            WHERE id = ?
            """,
            ("Casting đã duyệt; đang chờ tiếp tục", now, system_job_id),
        )
        conn.execute(
            """
            UPDATE competitor_dispatches
            SET status = 'queued', error = '', updated_at = ?
            WHERE system_job_id = ? AND video_id = ?
            """,
            (now, system_job_id, video_id),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    resumed = get_system_job(system_job_id)
    if not resumed:
        raise RuntimeError("Không đọc được job Radar sau khi duyệt casting.")
    return resumed


def list_video_cast_assignments(video_id: int) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM video_cast_assignments WHERE video_id = ? ORDER BY id", (video_id,)
    ).fetchall()
    conn.close()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["manifest"] = json.loads(item.pop("manifest_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            item["manifest"] = {}
        result.append(item)
    return result


def delete_video_cast_assignments(video_id: int) -> int:
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    cursor = conn.execute(
        "DELETE FROM video_cast_assignments WHERE video_id = ?", (video_id,)
    )
    conn.commit()
    conn.close()
    return cursor.rowcount


def get_speaker_voice_registry(prompt_version: str, speaker_key: str) -> dict | None:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT * FROM speaker_voice_registry
        WHERE prompt_version = ? AND speaker_key = ?
        """,
        (prompt_version, speaker_key),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def upsert_speaker_voice_registry(
    *,
    prompt_version: str,
    speaker_key: str,
    speaker_name: str,
    voice_id: str,
    profile_signature: str,
    last_video_id: int,
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO speaker_voice_registry (
            prompt_version, speaker_key, speaker_name, voice_id,
            profile_signature, last_video_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(prompt_version, speaker_key) DO UPDATE SET
            speaker_name = excluded.speaker_name,
            voice_id = excluded.voice_id,
            profile_signature = excluded.profile_signature,
            last_video_id = excluded.last_video_id,
            updated_at = excluded.updated_at
        """,
        (
            prompt_version,
            speaker_key,
            speaker_name,
            voice_id,
            profile_signature,
            last_video_id,
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        """
        SELECT * FROM speaker_voice_registry
        WHERE prompt_version = ? AND speaker_key = ?
        """,
        (prompt_version, speaker_key),
    ).fetchone()
    conn.close()
    return dict(row)


def create_video_quality_review(
    *,
    video_id: int,
    system_job_id: str,
    attempt: int,
    status: str,
    checks: dict,
    repair_stage: str = "",
    error: str = "",
) -> dict:
    now = utc_now()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        INSERT INTO video_quality_reviews (
            video_id, system_job_id, attempt, status, checks_json,
            repair_stage, error, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id, attempt) DO UPDATE SET
            system_job_id = excluded.system_job_id,
            status = excluded.status,
            checks_json = excluded.checks_json,
            repair_stage = excluded.repair_stage,
            error = excluded.error,
            updated_at = excluded.updated_at
        """,
        (
            video_id,
            system_job_id,
            max(1, int(attempt)),
            status,
            json.dumps(checks or {}, ensure_ascii=False),
            repair_stage,
            error,
            now,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM video_quality_reviews WHERE video_id = ? AND attempt = ?",
        (video_id, max(1, int(attempt))),
    ).fetchone()
    conn.close()
    return dict(row)


def list_video_quality_reviews(video_id: int) -> list[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM video_quality_reviews WHERE video_id = ? ORDER BY attempt",
        (video_id,),
    ).fetchall()
    conn.close()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["checks"] = json.loads(item.pop("checks_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            item["checks"] = {}
        result.append(item)
    return result


def get_latest_video_quality_review(video_id: int) -> dict | None:
    reviews = list_video_quality_reviews(video_id)
    return reviews[-1] if reviews else None
