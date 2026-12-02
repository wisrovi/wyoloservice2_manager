"""Manager Orchestrator Module.

Coordinates Optuna studies, suggesting hyperparameters and dispatching training trials
to workers through Celery. Ensures sequential execution and supports dynamic search spaces.
"""

import contextlib
import json
import os
import tempfile
import time
from typing import Any, NoReturn

import optuna  # pylint: disable=import-error
from celery import current_task  # pylint: disable=import-error
from optuna.storages import RDBStorage  # pylint: disable=import-error

from .celery_config import app as celery_app
from .utils.config_resolver import (
    BASE_DEFAULT_CONFIG,
    DEFAULT_REDIS_TTL_SECONDS,
    DEFAULT_REFERENCE_TIME_HOURS,
    TASK_FITNESS_MAP,
    deep_update,
    parse_user_train_time_hours,
    resolve_redis_ttl_seconds,
    resolve_study_configuration,
    resolve_style,
)
from .utils.queue_checker import check_queue_active, wait_for_result
from .utils.search_space_parser import parse_space
from .utils.study_callbacks import (
    StudyCancelCallback,
    StudyCancelledError,
    StudyProgressRecorder,
    TrialExecutionError,
    is_study_cancelled,
)
from .utils.trial_objective import OptunaTrialObjective
from .utils.wredis_client import create_wredis_client

VERSION: str = "v1.2.4"


def create_objective(full_config: dict[str, Any]) -> OptunaTrialObjective:
    """Instantiate Optuna trial objective callable for study execution.

    Args:
        full_config (dict[str, Any]): Complete study configuration.

    Returns:
        OptunaTrialObjective: Callable objective object for trial evaluations.
    """
    return OptunaTrialObjective(celery_app=celery_app, full_config=full_config)


def resolve_optuna_sampler(sampler_name: Any) -> Any:
    """Resolve Optuna sampler instance from case-insensitive name or alias.

    Supports `'tpe'` / `'TPESampler'`, `'cmaes'` / `'CmaEsSampler'`, and
    `'random'` / `'RandomSampler'` regardless of letter case.

    Args:
        sampler_name (Any): Configured sampler string.

    Returns:
        Any: Instantiated Optuna sampler object.

    Raises:
        ValueError: If sampler_name does not match a supported Optuna sampler.
    """
    normalized = str(sampler_name or "TPESampler").strip().lower().replace("_", "").replace("-", "")
    if normalized in ("tpe", "tpesampler"):
        return optuna.samplers.TPESampler()
    if normalized in ("random", "randomsampler"):
        return optuna.samplers.RandomSampler()
    if normalized in ("cmaes", "cmaessampler"):
        return optuna.samplers.CmaEsSampler()
    raise ValueError(f"Invalid sampler: {sampler_name}")


def _resolve_primary_optuna_url() -> str:
    """Build primary Optuna database URL honoring OPTUNA_DB_URL and POSTGRES_DB.

    Returns:
        str: SQLAlchemy database connection URL.
    """
    explicit_url = os.getenv("OPTUNA_DB_URL", "").strip()
    if explicit_url:
        return explicit_url
    control_host = os.getenv("CONTROL_HOST", "192.168.10.252")
    pg_user = os.getenv("POSTGRES_USER", "postgres")
    pg_pass = os.getenv("POSTGRES_PASSWORD", "postgres")
    pg_port = os.getenv("POSTGRES_PORT", "23436")
    pg_db = os.getenv("POSTGRES_DB", "wyoloservice")
    return f"postgresql://{pg_user}:{pg_pass}@{control_host}:{pg_port}/{pg_db}"  # pragma: allowlist secret


def _init_optuna_storage() -> RDBStorage:
    """Connect to configured Optuna RDB or fall back to `/tmp/optuna_study.db` SQLite.

    Returns:
        RDBStorage: Initialized relational database storage backend.
    """
    storage_url = _resolve_primary_optuna_url()
    try:
        storage = RDBStorage(storage_url, skip_compatibility_check=True)
        optuna.create_study(storage=storage, study_name="test_connection", load_if_exists=True)
        return storage
    except Exception:  # pylint: disable=broad-exception-caught
        default_sqlite = os.path.join(tempfile.gettempdir(), "optuna_study.db")
        sqlite_path = os.path.abspath(os.getenv("OPTUNA_SQLITE_PATH", default_sqlite))
        os.makedirs(os.path.dirname(sqlite_path), exist_ok=True)
        return RDBStorage(f"sqlite:///{sqlite_path}", skip_compatibility_check=True)


def _connect_redis_safely() -> Any:
    """Create a Redis client connected to the Celery broker URL.

    Returns:
        Any: Connected Redis client or None on failure.
    """
    try:
        return create_wredis_client(celery_app.conf.broker_url, socket_timeout=3.0)
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _cancelled_response(study_name: str) -> dict[str, Any]:
    """Return canonical study result payload for cancelled studies.

    Args:
        study_name (str): Name of the cancelled Optuna study.

    Returns:
        dict[str, Any]: Cancelled status result dictionary.
    """
    return {
        "status": "cancelled",
        "study_name": study_name,
        "best_params": {},
        "best_value": 0.0,
    }


def _record_study_failure_and_raise(
    r_client: Any,
    study_id: str,
    last_error: str,
    redis_ttl: int,
) -> NoReturn:
    """Persist study error message in Redis and raise a clear RuntimeError.

    Args:
        r_client (Any): Connected Redis client or None.
        study_id (str): Optuna study task identifier.
        last_error (str): Root failure message from failed trial executions.
        redis_ttl (int): Expiration time in seconds for the error key.

    Raises:
        RuntimeError: Always raised with full study ID and failure cause.
    """
    if r_client is not None and study_id:
        with contextlib.suppress(Exception):
            r_client.set(f"study:{study_id}:error", last_error, ex=redis_ttl)
    raise RuntimeError(f"All trials failed for study {study_id}: {last_error}")


@celery_app.task(name="tasks.manage_study")
def manage_study(full_config: dict[str, Any]) -> dict[str, Any]:  # pylint: disable=too-many-locals
    """Orchestrate entire Optuna study dispatching trials to Celery worker queues.

    Args:
        full_config (dict[str, Any]): Complete study configuration.

    Returns:
        dict[str, Any]: Study results including best parameters and objective value.

    Raises:
        ValueError: If an unsupported sampler name is specified.
        RuntimeError: If all trials in the current run fail.
    """
    try:
        req_id = getattr(getattr(current_task, "request", None), "id", None)
        full_config["study_id"] = str(req_id) if req_id else str(full_config.get("study_id") or "unknown")
    except Exception:  # pylint: disable=broad-exception-caught
        full_config["study_id"] = str(full_config.get("study_id") or "unknown")

    study_id = str(full_config.get("study_id", "unknown"))
    resolve_study_configuration(full_config)
    redis_ttl = resolve_redis_ttl_seconds(full_config)
    r_client = _connect_redis_safely()

    if r_client is not None:
        with contextlib.suppress(Exception):
            r_client.set(f"study:{study_id}:config", json.dumps(full_config), ex=redis_ttl)
            r_client.set(f"study:{study_id}:start_time", str(time.time()), ex=redis_ttl)

    sweeper_cfg: dict[str, Any] = full_config.get("sweeper", {})
    study_name: str = str(sweeper_cfg.get("study_name", "default_study"))
    n_trials: int = int(sweeper_cfg.get("n_trials", 10))
    sampler = resolve_optuna_sampler(sweeper_cfg.get("sampler", "TPESampler"))
    direction = (
        optuna.study.StudyDirection.MAXIMIZE
        if sweeper_cfg.get("direction", "maximize") == "maximize"
        else optuna.study.StudyDirection.MINIMIZE
    )

    try:
        if is_study_cancelled(r_client, study_id):
            return _cancelled_response(study_name)

        storage = _init_optuna_storage()
        study: optuna.Study = optuna.create_study(
            study_name=study_name,
            direction=direction,
            storage=storage,
            sampler=sampler,
            load_if_exists=True,
        )

        cancel_callback = StudyCancelCallback(broker_url=celery_app.conf.broker_url, study_id=study_id)
        objective_func = OptunaTrialObjective(celery_app=celery_app, full_config=full_config)

        try:
            study.optimize(
                objective_func,
                n_trials=n_trials,
                callbacks=[cancel_callback],
                catch=(TrialExecutionError,),
            )
        except StudyCancelledError:
            return _cancelled_response(study_name)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if cancel_callback.cancelled or objective_func.was_cancelled or is_study_cancelled(r_client, study_id):
                return _cancelled_response(study_name)
            _record_study_failure_and_raise(r_client, study_id, str(exc), redis_ttl)

        if cancel_callback.cancelled or objective_func.was_cancelled or is_study_cancelled(r_client, study_id):
            return _cancelled_response(study_name)

        if objective_func.succeeded_in_run == 0:
            last_err = objective_func.last_error or "No trial produced a valid metric"
            _record_study_failure_and_raise(r_client, study_id, last_err, redis_ttl)

        return {
            "status": "completed",
            "study_name": study_name,
            "best_params": study.best_params,
            "best_value": study.best_value,
        }
    finally:
        if r_client is not None and study_id:
            with contextlib.suppress(Exception):
                r_client.delete(f"study:{study_id}:active_trial")


__all__ = [
    "BASE_DEFAULT_CONFIG",
    "DEFAULT_REDIS_TTL_SECONDS",
    "DEFAULT_REFERENCE_TIME_HOURS",
    "TASK_FITNESS_MAP",
    "VERSION",
    "StudyCancelledError",
    "TrialExecutionError",
    "check_queue_active",
    "create_objective",
    "deep_update",
    "manage_study",
    "parse_space",
    "parse_user_train_time_hours",
    "resolve_optuna_sampler",
    "resolve_redis_ttl_seconds",
    "resolve_study_configuration",
    "resolve_style",
    "wait_for_result",
]
