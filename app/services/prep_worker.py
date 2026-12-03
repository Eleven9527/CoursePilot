"""Database-backed handout generation worker."""

import logging
import json
from opentelemetry.propagate import extract
from app.core.tracing import tracer
from datetime import datetime, timezone
from threading import Event

from fastapi import HTTPException

from app.api.v1.endpoints.prep import JobCancelled, LessonScope, authorize_role, build_handout, persist_draft
from app.core.config import settings
from app.core.database import begin_write, connect

logger = logging.getLogger(__name__)


def recover_jobs() -> None:
    with connect() as connection:
        connection.execute(
            """UPDATE prep_jobs SET status='queued',stage='queued',queued_at=?,started_at=NULL,finished_at=NULL
            WHERE status='running'""", (datetime.now(timezone.utc).isoformat(),),
        )


def process_job() -> bool:
    with connect() as connection:
        begin_write(connection)
        job = connection.execute(
            "SELECT * FROM prep_jobs WHERE status='queued' ORDER BY created_at,id LIMIT 1"
        ).fetchone()
        if job is None:
            return False
        job_id = job["id"]
        connection.execute(
            """UPDATE prep_jobs SET status='running',stage='retrieval',attempts=attempts+1,started_at=?
            WHERE id=?""", (datetime.now(timezone.utc).isoformat(), job_id),
        )

    def progress(stage):
        with connect() as connection:
            result = connection.execute(
                "UPDATE prep_jobs SET stage=? WHERE id=? AND status='running'", (stage, job_id),
            )
            if not result.rowcount:
                raise JobCancelled()

    def save(draft):
        authorize_role("teacher", draft.subject, "save_teaching_draft", job_id)
        persist_draft(draft, job_id, queued=True)
        return {"id": job_id}

    try:
        scope = LessonScope.model_validate(dict(job))
        authorize_role("teacher", scope.subject, "search_course_materials", job_id)
        original_draft = ""
        if job["original_draft_id"]:
            with connect() as connection:
                original = connection.execute(
                    "SELECT teacher FROM prep_drafts WHERE id=?", (job["original_draft_id"],),
                ).fetchone()
            if original is None:
                raise HTTPException(404, "原稿不存在")
            original_draft = original["teacher"]
        with tracer.start_as_current_span(
            "prep.worker", context=extract(json.loads(job["trace_context"])),
            attributes={"job.id": job_id, "job.attempt": job["attempts"] + 1},
            record_exception=False,
        ):
            build_handout(scope, save, progress, human_feedback=job["human_feedback"],
                          original_draft=original_draft)
    except JobCancelled:
        return True
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else "讲义生成发生内部错误"
        logger.exception("Handout job %s failed", job_id)
        with connect() as connection:
            connection.execute(
                "UPDATE prep_jobs SET status='failed',error=?,finished_at=? WHERE id=? AND status='running'",
                (detail, datetime.now(timezone.utc).isoformat(), job_id),
            )
    return True


def run_prep_worker(stop: Event) -> None:
    while not stop.is_set():
        try:
            if process_job():
                continue
        except Exception:
            logger.exception("Handout queue unavailable")
        stop.wait(max(0.2, settings.worker_poll_interval_seconds))
