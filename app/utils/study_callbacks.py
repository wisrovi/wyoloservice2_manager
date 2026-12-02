"""Study lifecycle callbacks, cancellation helpers, and progress tracking for Optuna."""

import contextlib
import json
import time
from typing import Any

import optuna  # pylint: disable=import-error
from optuna.trial import FrozenTrial  # pylint: disable=import-error

from .config_resolver import resolve_redis_ttl_seconds
from .wredis_client import create_wredis_client


class StudyCancelledError(Exception):
    """Raised when an Optuna study is cancelled via Redis control keys."""


class TrialExecutionError(RuntimeError):
    """Raised when all execution attempts of an Optuna trial fail."""


def is_study_cancelled(redis_client: Any, study_id: str | None) -> bool:
    """Check whether cancellation keys are set in Redis for the given study.

    Args:
        redis_client (Any): Connected Redis client instance or None.
        study_id (str | None): Unique Optuna study task identifier.

    Returns:
        bool: True if study cancellation has been requested, False otherwise.
    """
    if redis_client is None or not study_id:
        return False
    cancel_keys = (
        f"study:{study_id}:cancel",
        f"study:{study_id}:cancelled",
        f"wyolo:study:{study_id}:cancel",
    )
    try:
        return any(bool(redis_client.get(key)) for key in cancel_keys)
    except Exception:  # pylint: disable=broad-exception-caught
        return False


class StudyCancelCallback:
    """Callback monitoring Redis cancellation flags between Optuna trials."""

    def __init__(self, broker_url: str, study_id: str | None) -> None:
        """Initialize callback with Redis broker connection URL and study ID.

        Args:
            broker_url (str): Celery broker Redis URL.
            study_id (str | None): Unique study task identifier.
        """
        self.broker_url = broker_url
        self.study_id = study_id
        self.cancelled: bool = False

    def __call__(self, optuna_study: optuna.Study, trial: FrozenTrial) -> None:
        """Inspect Redis cancel keys and halt study optimization if signaled.

        Args:
            optuna_study (optuna.Study): Active Optuna study object.
            trial (FrozenTrial): Completed or failed trial metadata.
        """
        _ = trial
        with contextlib.suppress(Exception):
            r_client = create_wredis_client(self.broker_url, socket_timeout=3.0)
            if is_study_cancelled(r_client, self.study_id):
                self.cancelled = True
                if self.study_id:
                    with contextlib.suppress(Exception):
                        r_client.delete(f"study:{self.study_id}:active_trial")
                optuna_study.stop()


class StudyProgressRecorder:
    """Updates Redis with per-run completed trial counts, ETA projections, and status."""

    def __init__(self, broker_url: str, full_config: dict[str, Any]) -> None:
        """Initialize progress recorder with study metadata and zeroed per-run counter.

        Args:
            broker_url (str): Celery broker Redis URL.
            full_config (dict[str, Any]): Full study configuration.
        """
        self.broker_url = broker_url
        self.full_config = full_config
        self.study_id = full_config.get("study_id")
        self.n_trials = int(full_config.get("sweeper", {}).get("n_trials", 10))
        self.run_completed_trials: int = 0

    def record_progress(self, trial_num: int | None = None) -> None:
        """Increment per-run trial counter, calculate ETA, and write progress JSON to Redis.

        Args:
            trial_num (int | None): Optional Optuna trial number (ignored in favor of
                per-run counter so reusing study_name across runs never corrupts ETA).
        """
        _ = trial_num
        self.run_completed_trials += 1
        completed = min(self.run_completed_trials, max(1, self.n_trials))
        with contextlib.suppress(Exception):
            r_client = create_wredis_client(self.broker_url, socket_timeout=3.0)
            start_time_bytes = r_client.get(f"study:{self.study_id}:start_time")
            if start_time_bytes:
                study_start = float(start_time_bytes)
                elapsed = max(0.0, time.time() - study_start)
                avg_duration = elapsed / completed if completed > 0 else 0.0
                remaining = max(0, self.n_trials - completed)
                eta = round(remaining * avg_duration, 1) if remaining > 0 else 0.0
            else:
                eta = 0.0

            progress_data = {
                "completed_trials": completed,
                "total_trials": self.n_trials,
                "eta": eta,
            }
            redis_ttl = resolve_redis_ttl_seconds(self.full_config)
            r_client.set(
                f"study:{self.study_id}:progress",
                json.dumps(progress_data),
                ex=redis_ttl,
            )
