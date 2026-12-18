"""Celery queue inspection and cancellation-aware task waiting helpers."""

import contextlib
import time
from typing import Any

from celery.result import AsyncResult

from .study_callbacks import StudyCancelledError, is_study_cancelled

MANAGER_IDENTIFIERS = ("NAS_Train_service", "neuralforge-manager")


def _extract_job_id(job: Any) -> str | None:
    """Safely read Celery job identifier without dynamic reflection builtins."""
    with contextlib.suppress(AttributeError):
        raw_id = job.id
        return str(raw_id) if raw_id else None
    return None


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
        if not isinstance(queues_data, dict) or not queues_data:
            return False

        for worker_queues in queues_data.values():
            if not isinstance(worker_queues, list):
                continue
            for q_info in worker_queues:
                if isinstance(q_info, dict) and q_info.get("name") == queue_name:
                    return True
        return False
    except Exception:  # pylint: disable=broad-exception-caught
        return True


def _resolve_invoker_destinations(celery_app: Any) -> list[str] | None:
    """Return active non-manager invoker worker names, or None if inspection unavailable.

    Excludes NAS_Train_service, neuralforge-manager, and any worker consuming the
    'managers' queue so thread-pool manager processes never receive SIGTERM.

    Args:
        celery_app (Any): Celery application instance.

    Returns:
        list[str] | None: Filtered invoker worker destinations, or None when unavailable.
    """
    with contextlib.suppress(Exception):
        inspector = celery_app.control.inspect(timeout=2.0)
        queues_data = inspector.active_queues()
        if not isinstance(queues_data, dict) or not queues_data:
            return None

        invokers: list[str] = []
        for worker_name, worker_queues in queues_data.items():
            w_str = str(worker_name)
            if any(mgr_tag in w_str for mgr_tag in MANAGER_IDENTIFIERS):
                continue
            q_names = {
                str(q.get("name", ""))
                for q in (worker_queues if isinstance(worker_queues, list) else [])
                if isinstance(q, dict)
            }
            if "managers" in q_names:
                continue
            invokers.append(w_str)
        return invokers
    return None


def _abort_cancelled_trial_job(
    job: AsyncResult,
    redis_client: Any,
    study_id: str | None,
    celery_app: Any,
) -> None:
    """Signal worker cancellation in Redis, revoke Celery task on invokers, and clear active_trial.

    Args:
        job (AsyncResult): In-flight Celery trial result handle.
        redis_client (Any): Connected Redis client or None.
        study_id (str | None): Study identifier.
        celery_app (Any): Optional Celery application instance for control.revoke.
    """
    job_id = _extract_job_id(job)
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
            invoker_workers = _resolve_invoker_destinations(celery_app)
            if invoker_workers is None:
                celery_app.control.revoke(job_id, terminate=True, signal="SIGTERM")
            elif invoker_workers:
                celery_app.control.revoke(
                    job_id,
                    terminate=True,
                    signal="SIGTERM",
                    destination=invoker_workers,
                )
            else:
                celery_app.control.revoke(job_id, terminate=False)
        else:
            job.revoke(terminate=True, signal="SIGTERM")


def wait_for_result(
    job: AsyncResult,
    redis_client: Any = None,
    study_id: str | None = None,
    celery_app: Any = None,
) -> Any | None:
    """Poll safely until Celery task finishes or study cancellation is signaled.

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
                job_label = _extract_job_id(job) or "unknown"
                raise StudyCancelledError(f"Study {study_id} cancelled during trial {job_label}")
            time.sleep(1)

        if job.successful():
            return job.result
        return None
    except StudyCancelledError:
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        return None
