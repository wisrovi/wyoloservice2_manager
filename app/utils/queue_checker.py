"""Celery queue inspection and cancellation-aware task waiting helpers."""

import contextlib
import time
from typing import Any

from celery.result import AsyncResult

from .study_callbacks import StudyCancelledError, is_study_cancelled


def check_queue_active(app_instance: Any, queue_name: str) -> bool:
    """Verify that at least one worker is actively subscribed to the target queue.

    Args:
        app_instance (Any): Celery application instance.
        queue_name (str): Name of the queue to inspect.

    Returns:
        bool: True if queue is registered, False otherwise.
    """
    try:
        inspector = app_instance.control.inspect()
        queues_data = inspector.active_queues()
        if not queues_data:
            return False

        for worker_queues in queues_data.values():
            for q_info in worker_queues:
                if q_info.get("name") == queue_name:
                    return True
        return False
    except Exception:  # pylint: disable=broad-exception-caught
        return True


def _abort_cancelled_trial_job(
    job: AsyncResult,
    redis_client: Any,
    study_id: str | None,
    celery_app: Any,
) -> None:
    """Signal worker cancellation in Redis, revoke Celery task, and clear active_trial.

    Args:
        job (AsyncResult): In-flight Celery trial result handle.
        redis_client (Any): Connected Redis client or None.
        study_id (str | None): Study identifier.
        celery_app (Any): Optional Celery application instance for control.revoke.
    """
    job_id = getattr(job, "id", None)
    if redis_client is not None:
        if job_id:
            with contextlib.suppress(Exception):
                redis_client.set(f"task:{job_id}:cancel", "1", ex=3600)
                redis_client.set(f"wyolo:task:{job_id}:cancel", "1", ex=3600)
        if study_id:
            with contextlib.suppress(Exception):
                redis_client.delete(f"study:{study_id}:active_trial")

    with contextlib.suppress(Exception):
        if celery_app is not None and job_id:
            celery_app.control.revoke(job_id, terminate=True, signal="SIGTERM")
        elif hasattr(job, "revoke"):
            job.revoke(terminate=True, signal="SIGTERM")


def wait_for_result(
    job: AsyncResult,
    redis_client: Any = None,
    study_id: str | None = None,
    celery_app: Any = None,
) -> Any | None:
    """Poll safely until Celery task finishes or study cancellation is signaled.

    Checks `study:{study_id}:cancel` and `study:{study_id}:cancelled` every second.
    When cancelled, sets `task:{job.id}:cancel = "1"`, revokes the trial job with
    `terminate=True`, deletes `study:{study_id}:active_trial`, and raises
    `StudyCancelledError`.

    Args:
        job (AsyncResult): Celery asynchronous result proxy.
        redis_client (Any): Optional Redis client for cancellation polling.
        study_id (str | None): Optional Optuna study ID to watch for cancel signals.
        celery_app (Any): Optional Celery application instance to revoke tasks.

    Returns:
        Any | None: Result dictionary if successful, or None on worker failure.

    Raises:
        StudyCancelledError: If the study is cancelled while waiting for the job.
    """
    try:
        while not job.ready():
            if is_study_cancelled(redis_client, study_id):
                _abort_cancelled_trial_job(job, redis_client, study_id, celery_app)
                raise StudyCancelledError(f"Study {study_id} cancelled during trial {getattr(job, 'id', 'unknown')}")
            time.sleep(1)

        if job.successful():
            return job.result
        return None
    except StudyCancelledError:
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        return None
