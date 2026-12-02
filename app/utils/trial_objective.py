"""Optuna trial objective class dispatching distributed worker training tasks."""

import contextlib
import copy
import time
from typing import Any

from optuna.trial import Trial  # pylint: disable=import-error

from .config_resolver import (
    BASE_DEFAULT_CONFIG,
    TASK_FITNESS_MAP,
    deep_update,
    parse_user_train_time_hours,
)
from .queue_checker import check_queue_active, wait_for_result
from .search_space_parser import parse_space
from .study_callbacks import (
    StudyCancelledError,
    StudyProgressRecorder,
    TrialExecutionError,
    is_study_cancelled,
)
from .wredis_client import create_wredis_client


def _extract_valid_metric(result: Any) -> float | None:
    """Extract non-negative accuracy or fitness metric from worker result dict.

    Args:
        result (Any): Worker task result payload.

    Returns:
        float | None: Parsed metric score if valid and non-negative, else None.
    """
    if not isinstance(result, dict):
        return None
    if str(result.get("status", "")).lower() == "failed" or "error" in result:
        return None
    metric_key = None
    if "accuracy" in result and result["accuracy"] is not None:
        metric_key = "accuracy"
    elif "fitness" in result and result["fitness"] is not None:
        metric_key = "fitness"
    if metric_key is None:
        return None
    try:
        val = float(result[metric_key])
        return val if val >= 0.0 else None
    except (ValueError, TypeError):
        return None


def _describe_trial_failure(job: Any, result: Any) -> str:
    """Format a descriptive error string from a failed or invalid worker trial result.

    Args:
        job (Any): Celery AsyncResult proxy.
        result (Any): Returned result payload or None.

    Returns:
        str: Diagnostic error message.
    """
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    raw_job_res = getattr(job, "result", None)
    if result is None and raw_job_res is not None:
        return str(raw_job_res)
    return f"Invalid or missing metric from worker task {getattr(job, 'id', 'unknown')}: {result}"


# pylint: disable=too-many-instance-attributes
class OptunaTrialObjective:
    """Callable objective evaluated by Optuna for each trial configuration."""

    def __init__(self, celery_app: Any, full_config: dict[str, Any]) -> None:
        """Initialize objective with Celery application, study config, and run counters.

        Args:
            celery_app (Any): Configured Celery application instance.
            full_config (dict[str, Any]): Full user and default study configuration.
        """
        self.celery_app = celery_app
        self.full_config = full_config
        self.succeeded_in_run: int = 0
        self.failed_in_run: int = 0
        self.last_error: str = ""
        self.was_cancelled: bool = False

        sweeper_in = full_config.get("sweeper", {})
        if not isinstance(sweeper_in, dict):
            sweeper_in = {}
        priority = sweeper_in.get("priority", "low")
        target_queue = (
            sweeper_in.get("debug")
            or full_config.get("debug")
            or sweeper_in.get("target_worker_queue")
            or full_config.get("target_worker_queue")
        )

        if target_queue and not isinstance(target_queue, bool):
            self.worker_queue = str(target_queue)
        elif target_queue is True:
            self.worker_queue = "gpus_debug"
        else:
            self.worker_queue = f"gpus_{priority}"

        self.search_space: dict[str, Any] = sweeper_in.get("search_space", {})
        self.progress_recorder = StudyProgressRecorder(broker_url=celery_app.conf.broker_url, full_config=full_config)

    def _get_redis_client(self) -> Any:
        """Create a Redis client connected to the Celery broker URL.

        Returns:
            Any: Connected Redis client or None if unavailable.
        """
        try:
            return create_wredis_client(self.celery_app.conf.broker_url, socket_timeout=3.0)
        except Exception:  # pylint: disable=broad-exception-caught
            return None

    def _build_trial_config(self, trial: Trial) -> dict[str, Any]:
        """Construct concrete configuration dictionary for the current Optuna trial.

        Args:
            trial (Trial): Active Optuna trial object.

        Returns:
            dict[str, Any]: Trial configuration ready for GPU worker dispatch.
        """
        trial_config: dict[str, Any] = copy.deepcopy(BASE_DEFAULT_CONFIG)
        deep_update(trial_config, self.full_config)

        overrides: dict[str, Any] = parse_space(trial, self.search_space)
        deep_update(trial_config, overrides)

        user_time_hours = parse_user_train_time_hours(trial_config)
        if user_time_hours is not None:
            trial_config.setdefault("train", {})["time"] = user_time_hours
        elif isinstance(trial_config.get("train"), dict):
            trial_config["train"].pop("time", None)

        if "user_id" not in trial_config:
            trial_config["user_id"] = trial_config.get("metadata", {}).get("author", "wisrovi")

        sweeper_in = self.full_config.get("sweeper", {})
        if not isinstance(sweeper_in, dict):
            sweeper_in = {}
        default_fit = TASK_FITNESS_MAP.get(trial_config.get("style", "detect"), "metrics/mAP50-95(B)")
        trial_config["sweeper"] = {
            "study_name": sweeper_in.get("study_name", "optuna_study"),
            "fitness": sweeper_in.get("fitness", default_fit),
        }
        return trial_config

    def _abort_for_cancellation(self, trial: Trial, r_client: Any, study_id: str | None) -> None:
        """Mark objective as cancelled, stop Optuna study, and clear active_trial key.

        Args:
            trial (Trial): Active Optuna trial instance.
            r_client (Any): Redis client or None.
            study_id (str | None): Study identifier.
        """
        self.was_cancelled = True
        with contextlib.suppress(Exception):
            trial.study.stop()
        if r_client is not None and study_id:
            with contextlib.suppress(Exception):
                r_client.delete(f"study:{study_id}:active_trial")

    def __call__(self, trial: Trial) -> float:
        """Evaluate hyperparameter configuration on distributed worker queue.

        Args:
            trial (Trial): Active Optuna trial instance.

        Returns:
            float: Evaluated fitness or accuracy metric.

        Raises:
            StudyCancelledError: If study cancellation is signaled before or during trial.
            TrialExecutionError: If all retry attempts fail to produce a valid metric.
        """
        trial_config = self._build_trial_config(trial)
        study_id = str(self.full_config.get("study_id") or "") or None
        r_client = self._get_redis_client()

        check_queue_active(self.celery_app, self.worker_queue)

        max_retries = 3
        retry_delay = 5
        attempt = 0

        while attempt < max_retries:
            if is_study_cancelled(r_client, study_id):
                self._abort_for_cancellation(trial, r_client, study_id)
                raise StudyCancelledError(f"Study {study_id} cancelled before attempt {attempt + 1}")

            attempt += 1
            job = self.celery_app.send_task(
                "tasks.train_on_gpu_simple",
                args=[trial_config],
                queue=self.worker_queue,
            )
            try:
                result = wait_for_result(
                    job,
                    redis_client=r_client,
                    study_id=study_id,
                    celery_app=self.celery_app,
                )
            except StudyCancelledError:
                self._abort_for_cancellation(trial, r_client, study_id)
                raise

            acc = _extract_valid_metric(result)
            if acc is not None:
                self.succeeded_in_run += 1
                self.progress_recorder.record_progress(trial.number)
                return acc

            self.last_error = _describe_trial_failure(job, result)

            if attempt < max_retries:
                if is_study_cancelled(r_client, study_id):
                    self._abort_for_cancellation(trial, r_client, study_id)
                    raise StudyCancelledError(f"Study {study_id} cancelled prior to retry")
                time.sleep(retry_delay)

        self.failed_in_run += 1
        self.progress_recorder.record_progress(trial.number)
        err_msg = self.last_error or f"Trial {trial.number} failed after {max_retries} attempts"
        raise TrialExecutionError(err_msg)
