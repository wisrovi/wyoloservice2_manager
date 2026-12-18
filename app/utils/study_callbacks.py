"""Study lifecycle callbacks, cancellation helpers, and progress tracking for Optuna."""

import contextlib
import json
import time
from typing import Any

import optuna  # pylint: disable=import-error
from optuna.trial import FrozenTrial  # pylint: disable=import-error

from .config_resolver import resolve_redis_ttl_seconds
from .wredis_client import create_wredis_client

TRIALS_HISTORY_TTL = 604800


class StudyCancelledError(Exception):
    """Raised when an Optuna study is cancelled via Redis control keys."""


class TrialExecutionError(RuntimeError):
    """Raised when all execution attempts of an Optuna trial fail."""


def is_study_cancelled(redis_client: Any, study_id: str | None) -> bool:
    """Check whether cancellation keys or Celery REVOKED metadata exist in Redis."""
    if redis_client is None or not study_id:
        return False
    cancel_keys = (
        f"study:{study_id}:cancel",
        f"study:{study_id}:cancelled",
        f"wyolo:study:{study_id}:cancel",
    )
    try:
        if any(bool(redis_client.get(key)) for key in cancel_keys):
            return True
        raw_meta = redis_client.get(f"celery-task-meta-{study_id}")
        if raw_meta:
            meta_str = raw_meta.decode("utf-8") if isinstance(raw_meta, bytes) else str(raw_meta)
            meta_obj = json.loads(meta_str)
            if isinstance(meta_obj, dict) and str(meta_obj.get("status", "")).upper() == "REVOKED":
                return True
    except Exception:  # pylint: disable=broad-exception-caught
        return False
    return False


def _resolve_trial_args(
    trial_num: Any,
    trial: Any,
    value: float | None,
    fallback_num: int,
) -> tuple[int, Any, float | None, dict[str, Any]]:
    """Normalize flexible record_progress arguments into (number, trial, value, params)."""
    if trial is None and trial_num is not None and not isinstance(trial_num, (int, float)):
        trial = trial_num
    resolved_num = int(trial_num) if isinstance(trial_num, (int, float)) else fallback_num
    if not isinstance(trial_num, (int, float)) and trial is not None:
        with contextlib.suppress(Exception):
            resolved_num = int(trial.number)
    if value is None and trial is not None:
        with contextlib.suppress(Exception):
            if trial.value is not None:
                value = float(trial.value)
    params_dict: dict[str, Any] = {}
    if trial is not None:
        with contextlib.suppress(Exception):
            params_dict = dict(trial.params)
    return resolved_num, trial, value, params_dict


class StudyCancelCallback:
    """Callback monitoring Redis cancellation flags between Optuna trials."""

    def __init__(self, broker_url: str, study_id: str | None) -> None:
        """Initialize callback with Redis broker connection URL and study ID."""
        self.broker_url = broker_url
        self.study_id = study_id
        self.cancelled: bool = False

    def __call__(self, optuna_study: optuna.Study, trial: FrozenTrial) -> None:
        """Inspect Redis cancel keys and halt study optimization if signaled."""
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
    """Updates Redis with per-run completed trial history, fitness, ETA, and progress."""

    def __init__(self, broker_url: str, full_config: dict[str, Any]) -> None:
        """Initialize progress recorder with study metadata and zeroed per-run state."""
        self.broker_url = broker_url
        self.full_config = full_config
        self.study_id = full_config.get("study_id")
        raw_sweeper = full_config.get("sweeper")
        sweeper_cfg = raw_sweeper if isinstance(raw_sweeper, dict) else {}
        self.n_trials = int(sweeper_cfg.get("n_trials", 10))
        self.direction = str(sweeper_cfg.get("direction", "maximize")).lower()
        self.run_completed_trials: int = 0
        self.best_fitness: float | None = None

    def _update_best_fitness(self, val: float) -> float:
        """Update and return best objective fitness observed in the current run."""
        if self.best_fitness is None:
            self.best_fitness = val
        elif self.direction == "minimize":
            self.best_fitness = min(self.best_fitness, val)
        else:
            self.best_fitness = max(self.best_fitness, val)
        return self.best_fitness

    def _append_completed_trial(self, r_client: Any, trial_number: int, val: float, params: dict[str, Any]) -> None:
        """Append completed trial record to study:{study_id}:trials JSON list in Redis."""
        if not self.study_id:
            return
        trials_key = f"study:{self.study_id}:trials"
        trials_list: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            raw_existing = r_client.get(trials_key)
            if raw_existing:
                txt = raw_existing.decode("utf-8") if isinstance(raw_existing, bytes) else str(raw_existing)
                parsed = json.loads(txt)
                if isinstance(parsed, list):
                    trials_list = parsed
        trials_list.append(
            {
                "trial": trial_number,
                "trial_number": trial_number,
                "value": val,
                "fitness": val,
                "state": "COMPLETE",
                "params": params,
            }
        )
        r_client.set(trials_key, json.dumps(trials_list), ex=TRIALS_HISTORY_TTL)

    def _compute_eta(self, r_client: Any, completed: int) -> float:
        """Compute remaining ETA seconds from study start_time in Redis."""
        start_time_bytes = r_client.get(f"study:{self.study_id}:start_time")
        if not start_time_bytes:
            return 0.0
        elapsed = max(0.0, time.time() - float(start_time_bytes))
        avg_duration = elapsed / completed if completed > 0 else 0.0
        remaining = max(0, self.n_trials - completed)
        return round(remaining * avg_duration, 1) if remaining > 0 else 0.0

    def record_progress(self, trial_num: Any = None, trial: Any = None, value: float | None = None) -> None:
        """Record trial completion, update study:{id}:trials, and publish progress JSON."""
        resolved_num, _, resolved_val, params_dict = _resolve_trial_args(
            trial_num, trial, value, self.run_completed_trials
        )
        self.run_completed_trials += 1
        completed = min(self.run_completed_trials, max(1, self.n_trials))
        if resolved_val is not None:
            self._update_best_fitness(resolved_val)

        with contextlib.suppress(Exception):
            r_client = create_wredis_client(self.broker_url, socket_timeout=3.0)
            if resolved_val is not None:
                self._append_completed_trial(r_client, resolved_num, resolved_val, params_dict)

            progress_data: dict[str, Any] = {
                "completed_trials": completed,
                "current_trial": completed,
                "total_trials": self.n_trials,
                "trial_number": resolved_num,
                "best_fitness": self.best_fitness if self.best_fitness is not None else 0.0,
                "eta": self._compute_eta(r_client, completed),
            }
            existing_raw = r_client.get(f"study:{self.study_id}:progress")
            if existing_raw:
                with contextlib.suppress(Exception):
                    prev_str = existing_raw.decode("utf-8") if isinstance(existing_raw, bytes) else str(existing_raw)
                    prev_obj = json.loads(prev_str)
                    if isinstance(prev_obj, dict):
                        for ep_key in ("current_epoch", "total_epochs"):
                            if ep_key in prev_obj:
                                progress_data[ep_key] = prev_obj[ep_key]

            r_client.set(
                f"study:{self.study_id}:progress",
                json.dumps(progress_data),
                ex=resolve_redis_ttl_seconds(self.full_config),
            )
