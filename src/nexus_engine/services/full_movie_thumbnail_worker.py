"""Explicitly-started coordinator for local full-movie thumbnail jobs."""

from __future__ import annotations

import threading

from nexus_engine.services import database as db, full_movie_thumbnail_pipeline
from nexus_engine.services.production_coordinator import ProductionCoordinator


JOB_TYPE = full_movie_thumbnail_pipeline.JOB_TYPE
_LOCK = threading.Lock()
_COORDINATOR: ProductionCoordinator | None = None


def _coordinator() -> ProductionCoordinator:
    global _COORDINATOR
    with _LOCK:
        if _COORDINATOR is None:
            _COORDINATOR = ProductionCoordinator(
                {JOB_TYPE: full_movie_thumbnail_pipeline.execute},
                error_handler=full_movie_thumbnail_pipeline.handle_error,
            )
        return _COORDINATOR


def kick() -> None:
    _coordinator().wake()


def stop() -> None:
    with _LOCK:
        coordinator = _COORDINATOR
    if coordinator is None:
        return
    current_job_id = str(coordinator.status().get("current_job_id") or "")
    if current_job_id:
        current = db.get_system_job(current_job_id)
        if current and current.get("status") == "running":
            db.update_system_job(
                current_job_id,
                status="paused",
                progress=(
                    "Nexus đang dừng; checkpoint thumbnail được giữ để tiếp tục thủ công."
                ),
                error="",
                cancel_requested=0,
                finished_at="",
            )
    coordinator.stop()


def status() -> dict:
    with _LOCK:
        coordinator = _COORDINATOR
    if coordinator is None:
        return {
            "running": False,
            "ready": False,
            "current_job_id": "",
            "registered_job_types": [JOB_TYPE],
        }
    return coordinator.status()


def pause(job_id: str) -> dict | None:
    job = db.get_system_job(job_id)
    if not job:
        return None
    if job.get("status") == "running":
        return db.update_system_job(
            job_id,
            status="paused",
            progress="Đã tạm dừng; thumbnail hoàn tất trước đó được giữ lại",
            error="",
            cancel_requested=0,
            finished_at="",
        )
    return db.pause_system_job(job_id)


def resume(job_id: str) -> dict | None:
    job = db.get_system_job(job_id)
    if not job:
        return None
    if str(job.get("job_type") or "") != JOB_TYPE:
        raise ValueError("Job không phải tác vụ tạo thumbnail phim.")
    if job.get("status") != "paused":
        raise ValueError("Chỉ có thể tiếp tục job thumbnail đang tạm dừng.")
    result = dict(job.get("result") or {})
    result.pop("attention_required", None)
    result.pop("details", None)
    result.pop("browser_recovery", None)
    return db.update_system_job(
        job_id,
        status="queued",
        progress="Đang chờ tiếp tục tạo thumbnail từ checkpoint",
        result_json=result,
        error="",
        recovery_count=0,
        next_retry_at="",
        cancel_requested=0,
        started_at="",
        finished_at="",
    )


def cancel_running(job_id: str) -> dict | None:
    return db.request_cancel_system_job(job_id)


def pause_after_restart() -> int:
    db.recover_interrupted_system_jobs(JOB_TYPE)
    jobs = db.list_system_jobs(
        limit=None,
        job_type=JOB_TYPE,
        statuses={"queued", "retry_wait"},
    )
    paused = 0
    for job in jobs:
        result = dict(job.get("result") or {})
        result["attention_required"] = "full_movie_thumbnail_resume_after_restart"
        updated = db.update_system_job(
            str(job["id"]),
            status="paused",
            progress=(
                "Thumbnail đã giữ checkpoint sau khi Nexus khởi động lại; "
                "bấm Tiếp tục để chạy tiếp."
            ),
            result_json=result,
            error="",
            next_retry_at="",
            cancel_requested=0,
            finished_at="",
        )
        if updated:
            paused += 1
    return paused
