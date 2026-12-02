"""Single-thread coordinator for durable production jobs."""

from __future__ import annotations

import threading
import sqlite3
import logging
from collections.abc import Callable
from pathlib import Path

from nexus_engine.services import database as db

logger = logging.getLogger(__name__)


JobHandler = Callable[[dict], None]
ErrorHandler = Callable[[dict, Exception], None]
MaintenanceHandler = Callable[[], None]


class ProductionCoordinator:
    def __init__(
        self,
        handlers: dict[str, JobHandler],
        *,
        error_handler: ErrorHandler,
        maintenance_handler: MaintenanceHandler | None = None,
    ) -> None:
        self._handlers = dict(handlers)
        self._job_types = tuple(handlers)
        self._error_handler = error_handler
        self._maintenance_handler = maintenance_handler
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._current_job_id = ""

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                self._wake_event.set()
                return
            for job_type in self._job_types:
                try:
                    db.recover_interrupted_system_jobs(job_type)
                except Exception as rec_exc:
                    logger.warning("Failed to recover interrupted jobs for %s: %s", job_type, rec_exc)
            self._stop_event.clear()
            self._ready_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                daemon=True,
                name="production-coordinator",
            )
            self._thread.start()
        if not self._ready_event.wait(timeout=5):
            raise RuntimeError("Production coordinator không khởi động kịp thời.")

    def stop(self, timeout: float = 10) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._state_lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def wake(self) -> None:
        self.start()
        self._wake_event.set()

    def status(self) -> dict:
        with self._state_lock:
            thread = self._thread
            current_job_id = self._current_job_id
        running = bool(thread and thread.is_alive() and self._ready_event.is_set())
        return {
            "running": running,
            "ready": running and not self._stop_event.is_set(),
            "current_job_id": current_job_id,
            "registered_job_types": list(self._job_types),
        }

    def _next_wait_seconds(self) -> float | None:
        try:
            delays = [
                delay
                for job_type in self._job_types
                if (delay := db.get_next_system_job_retry_delay(job_type))
                is not None
            ]
        except sqlite3.OperationalError:
            return 0.25
        return max(0.05, min(delays)) if delays else 3.0

    def _claim_next(self) -> dict | None:
        for job_type in self._job_types:
            job = db.claim_next_system_job(job_type)
            if job is not None:
                return job
        return None

    def _run(self) -> None:
        owned_database_path = str(Path(db.DB_PATH).resolve())
        self._ready_event.set()
        try:
            while not self._stop_event.is_set():
                if str(Path(db.DB_PATH).resolve()) != owned_database_path:
                    self._wake_event.wait(timeout=0.25)
                    self._wake_event.clear()
                    continue
                try:
                    if self._maintenance_handler is not None:
                        try:
                            self._maintenance_handler()
                        except Exception as exc:
                            logger.warning("Production maintenance check failed: %s", exc)
                    job = self._claim_next()
                except sqlite3.OperationalError:
                    self._wake_event.wait(timeout=0.25)
                    self._wake_event.clear()
                    continue
                if job is None:
                    self._wake_event.wait(timeout=self._next_wait_seconds())
                    self._wake_event.clear()
                    continue
                with self._state_lock:
                    self._current_job_id = str(job["id"])
                try:
                    self._handlers[str(job["job_type"])](job)
                except Exception as exc:
                    try:
                        self._error_handler(job, exc)
                    except Exception as handler_exc:
                        logger.error(
                            "Production coordinator error handler failed for job %s: %s",
                            job.get("id"),
                            handler_exc,
                            exc_info=True,
                        )
                finally:
                    with self._state_lock:
                        self._current_job_id = ""
        finally:
            self._ready_event.clear()
