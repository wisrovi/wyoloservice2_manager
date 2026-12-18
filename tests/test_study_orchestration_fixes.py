# mypy: ignore-errors
# pylint: disable=all
# ruff: noqa
"""Comprehensive unit tests for Orchestrator Manager bug fixes (v1.2.4).

This test module thoroughly validates:
1. Optuna storage resolution (`_resolve_primary_optuna_url` and `_init_optuna_storage`):
   - Prioritizing `OPTUNA_DB_URL` when set in the environment.
   - Defaulting PostgreSQL database name to `POSTGRES_DB` (fallback `'wyoloservice'`).
   - Falling back cleanly to SQLite at `/tmp/optuna_study.db` (or `OPTUNA_SQLITE_PATH`)
     and creating parent directories safely when PostgreSQL is unreachable.
2. Case-insensitive Optuna sampler normalization (`resolve_optuna_sampler`):
   - `'tpe'` / `'TPESampler'` -> `TPESampler`
   - `'cmaes'` / `'CmaEsSampler'` -> `CmaEsSampler`
   - `'random'` / `'RandomSampler'` -> `RandomSampler`
   - Rejecting unknown sampler names with `ValueError`.
3. Per-run trial progress tracking (`StudyProgressRecorder`):
   - Using `run_completed_trials` starting at `0` per `manage_study` invocation rather
     than `trial.number + 1`, preventing corrupted `completed_trials` and `eta` when
     reusing an existing `study_name` across multiple runs.
4. End-to-end cancellation and cleanup:
   - Detecting `study:{study_id}:cancel` and `study:{study_id}:cancelled` before
     optimization starts, before retries in `OptunaTrialObjective`, and every second
     inside `wait_for_result` (`queue_checker.py`).
   - Setting `task:{job.id}:cancel = "1"`, revoking active Celery tasks with
     `terminate=True`, deleting `study:{study_id}:active_trial`, and returning
     `{"status": "cancelled", "study_name": ..., "best_params": {}, "best_value": 0.0}`
     without crashing even when 0 trials have completed.
   - Always deleting `study:{study_id}:active_trial` in `manage_study`'s `finally:` block.
5. All-trials-failed error reporting:
   - Tracking `succeeded_in_run` for the current `manage_study` invocation so that if
     all attempts/trials fail (even if an older run on the same `study_name` had a
     completed trial), `study:{study_id}:error` is written to Redis and a clear
     `RuntimeError("All trials failed for study ...")` is raised instead of returning `0.0`
     or stale `best_value`.
6. Celery 7-day visibility timeout (`604800s`) and result expiry (`604800s`).
"""

import json
import os
import sys
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


def _ensure_real_manager_modules() -> Any:
    """Purge any MagicMock placeholders injected by lightweight tests and import real modules."""
    for mod_name in list(sys.modules.keys()):
        mod_obj = sys.modules.get(mod_name)
        if isinstance(mod_obj, MagicMock) or mod_name.startswith(("app.", "user_orchestrator", "utils.")):
            sys.modules.pop(mod_name, None)

    import optuna  # noqa: F401
    import app.celery_config as celery_config
    import app.user_orchestrator as uo
    import app.utils.queue_checker as qc
    import app.utils.study_callbacks as sc
    import app.utils.trial_objective as to

    return uo, qc, sc, to, celery_config


class FakeRedis:
    """In-memory Redis double for testing cancellation signals, telemetry, and error keys."""

    def __init__(self) -> None:
        """Initialize empty key-value store."""
        self.kv: dict[str, tuple[str, int | None]] = {}
        self.deleted_keys: list[str] = []

    def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        """Store string key with optional TTL and NX flag."""
        if nx and key in self.kv:
            return False
        self.kv[key] = (str(value), ex)
        return True

    def get(self, key: str) -> bytes | None:
        """Retrieve UTF-8 encoded value bytes for key."""
        if key not in self.kv:
            return None
        return self.kv[key][0].encode("utf-8")

    def delete(self, key: str) -> None:
        """Remove key from store and record deletion."""
        self.deleted_keys.append(key)
        self.kv.pop(key, None)


class FakeAsyncJob:
    """Simulated Celery AsyncResult supporting polling, failure payloads, and revocation."""

    def __init__(
        self,
        job_id: str,
        ready_sequence: list[bool],
        successful: bool = True,
        result: Any = None,
        on_poll: Any = None,
    ) -> None:
        """Initialize simulated Celery job handle."""
        self.id = job_id
        self._seq = list(ready_sequence)
        self._successful = successful
        self.result = result
        self._on_poll = on_poll
        self.revoked_with: dict[str, Any] | None = None

    def ready(self) -> bool:
        """Simulate readiness polling sequence."""
        if self._on_poll is not None:
            self._on_poll()
        if self._seq:
            return self._seq.pop(0)
        return True

    def successful(self) -> bool:
        """Return whether the simulated task succeeded."""
        return self._successful

    def revoke(self, terminate: bool = False, signal: str = "SIGTERM") -> None:
        """Record task revocation arguments."""
        self.revoked_with = {"terminate": terminate, "signal": signal}


def test_optuna_db_url_priority_and_sqlite_tmp_fallback(tmp_path):
    """Validates OPTUNA_DB_URL override, POSTGRES_DB default, and /tmp SQLite fallback."""
    uo, _, _, _, celery_config = _ensure_real_manager_modules()

    assert celery_config.app.conf.result_expires == 604800  # nosec B101
    assert celery_config.app.conf.broker_transport_options["visibility_timeout"] == 604800  # nosec B101

    custom_url = "postgresql://u:p@dbhost:5432/custom_optuna"  # pragma: allowlist secret
    with patch.dict(os.environ, {"OPTUNA_DB_URL": custom_url}, clear=False):
        assert uo._resolve_primary_optuna_url() == custom_url  # nosec B101

    with patch.dict(os.environ, {"OPTUNA_DB_URL": "", "CONTROL_HOST": "10.0.0.5"}, clear=False):
        os.environ.pop("POSTGRES_DB", None)
        assert uo._resolve_primary_optuna_url().endswith("@10.0.0.5:23436/wyoloservice")  # nosec B101

    nested_sqlite = str(tmp_path / "nested_dir" / "optuna_study.db")
    with patch.dict(
        os.environ,
        {
            "OPTUNA_DB_URL": "postgresql://invalid:invalid@127.0.0.1:1/nonexistent",  # pragma: allowlist secret
            "OPTUNA_SQLITE_PATH": nested_sqlite,
        },
        clear=False,
    ):
        storage = uo._init_optuna_storage()
        assert os.path.exists(nested_sqlite)  # nosec B101
        assert nested_sqlite in storage.url  # nosec B101


def test_sampler_aliases_case_insensitive():
    """Validates case-insensitive resolution for TPE, CmaEs, and Random samplers."""
    import optuna

    uo, _, _, _, _ = _ensure_real_manager_modules()

    for alias in ("tpe", "TPE", "tpesampler", "TPESampler"):
        assert isinstance(uo.resolve_optuna_sampler(alias), optuna.samplers.TPESampler)  # nosec B101
    for alias in ("cmaes", "CMAES", "cma-es", "cmaessampler", "CmaEsSampler"):
        assert isinstance(uo.resolve_optuna_sampler(alias), optuna.samplers.CmaEsSampler)  # nosec B101
    for alias in ("random", "RANDOM", "randomsampler", "RandomSampler"):
        assert isinstance(uo.resolve_optuna_sampler(alias), optuna.samplers.RandomSampler)  # nosec B101

    with pytest.raises(ValueError, match="Invalid sampler"):
        uo.resolve_optuna_sampler("NonExistentSampler")


def test_progress_recorder_uses_per_run_counter_across_reused_studies():
    """Validates that StudyProgressRecorder counts trials within the current run starting at 0."""
    _, _, sc, _, _ = _ensure_real_manager_modules()

    fake_redis = FakeRedis()
    fake_redis.set("study:study-reuse-1:start_time", str(time.time() - 10.0))

    recorder = sc.StudyProgressRecorder(
        broker_url="redis://localhost:23437/0",
        full_config={"study_id": "study-reuse-1", "sweeper": {"n_trials": 4}},
    )
    assert recorder.run_completed_trials == 0  # nosec B101

    with patch("app.utils.study_callbacks.create_wredis_client", return_value=fake_redis):
        recorder.record_progress(trial_num=20)
        raw_prog, _ = fake_redis.kv["study:study-reuse-1:progress"]
        prog = json.loads(raw_prog)
        assert prog["completed_trials"] == 1  # nosec B101
        assert prog["total_trials"] == 4  # nosec B101
        assert prog["eta"] > 0.0  # nosec B101

        recorder.record_progress(trial_num=21)
        raw_prog2, _ = fake_redis.kv["study:study-reuse-1:progress"]
        prog2 = json.loads(raw_prog2)
        assert prog2["completed_trials"] == 2  # nosec B101
        assert prog2["total_trials"] == 4  # nosec B101


def test_wait_for_result_polls_cancellation_sets_task_cancel_and_revokes():
    """Validates that wait_for_result checks cancel keys every second, sets task cancel, and revokes."""
    _, qc, sc, _, _ = _ensure_real_manager_modules()

    fake_redis = FakeRedis()
    fake_redis.set("study:study-cancel-live:active_trial", '{"trial_id":"job-99"}')
    fake_celery = MagicMock()
    polls = {"count": 0}

    def trigger_cancel_on_second_poll() -> None:
        """Flip Redis cancelled key on the second readiness check."""
        polls["count"] += 1
        if polls["count"] >= 2:
            fake_redis.set("study:study-cancel-live:cancelled", "1")

    job = FakeAsyncJob(
        job_id="job-99",
        ready_sequence=[False, False, False],
        on_poll=trigger_cancel_on_second_poll,
    )

    with patch("app.utils.queue_checker.time.sleep"):
        with pytest.raises(sc.StudyCancelledError):
            qc.wait_for_result(
                job,
                redis_client=fake_redis,
                study_id="study-cancel-live",
                celery_app=fake_celery,
            )

    assert fake_redis.kv["task:job-99:cancel"][0] == "1"  # nosec B101
    assert "study:study-cancel-live:active_trial" not in fake_redis.kv  # nosec B101
    fake_celery.control.revoke.assert_called_once_with("job-99", terminate=True, signal="SIGTERM")


def test_manage_study_pre_start_and_mid_run_cancellation_zero_trials_safe(tmp_path):
    """Validates pre-optimization cancellation returning cancelled dict without crashing."""
    uo, _, _, _, _ = _ensure_real_manager_modules()

    sqlite_db = str(tmp_path / "cancel_test.db")
    fake_redis = FakeRedis()
    fake_redis.set("study:pre-cancel-id:cancel", "1")
    fake_redis.set("study:pre-cancel-id:active_trial", "stale")

    mock_task = MagicMock()
    mock_task.request.id = "pre-cancel-id"

    with (
        patch.dict(
            os.environ,
            {
                "OPTUNA_DB_URL": "postgresql://bad:bad@127.0.0.1:1/bad",  # pragma: allowlist secret
                "OPTUNA_SQLITE_PATH": sqlite_db,
            },
            clear=False,
        ),
        patch.object(uo, "current_task", mock_task),
        patch("app.user_orchestrator.create_wredis_client", return_value=fake_redis),
        patch("app.utils.study_callbacks.create_wredis_client", return_value=fake_redis),
        patch("app.utils.trial_objective.create_wredis_client", return_value=fake_redis),
    ):
        res = uo.manage_study(
            {
                "model": "yolo11n.pt",
                "train": {"data": "/datasets/d.yaml", "epochs": 2},
                "sweeper": {"study_name": "cancel_zero_study", "sampler": "tpe", "n_trials": 3},
            }
        )

    expected = {
        "status": "cancelled",
        "study_name": "cancel_zero_study",
        "best_params": {},
        "best_value": 0.0,
    }
    assert res == expected  # nosec B101
    assert "study:pre-cancel-id:active_trial" not in fake_redis.kv  # nosec B101


def test_manage_study_all_trials_failed_raises_runtime_error_even_with_stale_prior_run(tmp_path):
    """Validates that all-trials-failed raises RuntimeError and records study:{id}:error in Redis."""
    uo, _, _, _, _ = _ensure_real_manager_modules()

    sqlite_db = str(tmp_path / "all_failed_test.db")
    fake_redis = FakeRedis()

    task_run1 = MagicMock()
    task_run1.request.id = "study-run-ok"
    ok_job = FakeAsyncJob(job_id="job-ok-1", ready_sequence=[True], successful=True, result={"accuracy": 0.91})

    with (
        patch.dict(
            os.environ,
            {
                "OPTUNA_DB_URL": "postgresql://bad:bad@127.0.0.1:1/bad",  # pragma: allowlist secret
                "OPTUNA_SQLITE_PATH": sqlite_db,
            },
            clear=False,
        ),
        patch.object(uo, "current_task", task_run1),
        patch("app.user_orchestrator.create_wredis_client", return_value=fake_redis),
        patch("app.utils.study_callbacks.create_wredis_client", return_value=fake_redis),
        patch("app.utils.trial_objective.create_wredis_client", return_value=fake_redis),
        patch.object(uo.celery_app, "send_task", return_value=ok_job),
        patch("app.utils.trial_objective.check_queue_active", return_value=True),
    ):
        res_ok = uo.manage_study(
            {
                "model": "yolo11n.pt",
                "train": {"data": "/datasets/d.yaml", "epochs": 2},
                "sweeper": {"study_name": "shared_study", "sampler": "random", "n_trials": 1},
            }
        )
        assert res_ok["status"] == "completed"  # nosec B101
        assert res_ok["best_value"] == 0.91  # nosec B101

    task_run2 = MagicMock()
    task_run2.request.id = "study-run-oom"
    fake_redis.set("study:study-run-oom:active_trial", '{"trial_id":"job-oom"}')
    oom_job = FakeAsyncJob(
        job_id="job-oom",
        ready_sequence=[True],
        successful=False,
        result=RuntimeError("Executor terminated by OOMKilled (exit code 137): container exceeded RAM limit."),
    )

    with (
        patch.dict(
            os.environ,
            {
                "OPTUNA_DB_URL": "postgresql://bad:bad@127.0.0.1:1/bad",  # pragma: allowlist secret
                "OPTUNA_SQLITE_PATH": sqlite_db,
            },
            clear=False,
        ),
        patch.object(uo, "current_task", task_run2),
        patch("app.user_orchestrator.create_wredis_client", return_value=fake_redis),
        patch("app.utils.study_callbacks.create_wredis_client", return_value=fake_redis),
        patch("app.utils.trial_objective.create_wredis_client", return_value=fake_redis),
        patch("app.utils.trial_objective.time.sleep"),
        patch.object(uo.celery_app, "send_task", return_value=oom_job),
        patch("app.utils.trial_objective.check_queue_active", return_value=True),
    ):
        with pytest.raises(RuntimeError, match=r"All trials failed for study study-run-oom:.*OOMKilled"):
            uo.manage_study(
                {
                    "model": "yolo11n.pt",
                    "train": {"data": "/datasets/d.yaml", "epochs": 2},
                    "sweeper": {"study_name": "shared_study", "sampler": "tpe", "n_trials": 1},
                }
            )

    assert "OOMKilled" in fake_redis.kv["study:study-run-oom:error"][0]  # nosec B101
    assert "study:study-run-oom:active_trial" not in fake_redis.kv  # nosec B101


def test_wredis_client_factory_instantiates_redis_hash_manager():
    """Validates that create_wredis_client delegates connection creation to wredis.hash.RedisHashManager."""
    _ensure_real_manager_modules()
    from app.utils.wredis_client import create_wredis_client

    mock_hm = MagicMock()
    mock_hm.redis_client.connection_pool.connection_kwargs = {}
    with patch("app.utils.wredis_client.RedisHashManager", return_value=mock_hm) as mock_cls:
        client = create_wredis_client("redis://192.168.10.252:23437/1", socket_timeout=3.0)
        mock_cls.assert_called_once_with(host="192.168.10.252", port=23437, db=1, verbose=False)
        assert client is mock_hm.redis_client  # nosec B101
        assert mock_hm.redis_client.connection_pool.connection_kwargs["socket_timeout"] == 3.0  # nosec B101


def test_v125_revoked_meta_trials_list_trial_id_and_invoker_scoped_revoke():
    """Validates v1.2.5 REVOKED metadata detection, trials list telemetry, trial_id injection, and revoke destination."""
    import app as app_pkg

    uo, qc, sc, to, _ = _ensure_real_manager_modules()
    assert app_pkg.__version__ == "1.2.6"  # nosec B101
    assert uo.VERSION == "v1.2.6"  # nosec B101

    fake_redis = FakeRedis()
    fake_redis.set("celery-task-meta-study-rev-01", json.dumps({"status": "REVOKED", "result": None}))
    assert sc.is_study_cancelled(fake_redis, "study-rev-01") is True  # nosec B101

    recorder = sc.StudyProgressRecorder(
        broker_url="redis://localhost:23437/0",
        full_config={"study_id": "study-hist-01", "sweeper": {"n_trials": 3, "direction": "maximize"}},
    )
    fake_trial = MagicMock()
    fake_trial.number = 0
    fake_trial.params = {"lr0": 0.005}
    with patch("app.utils.study_callbacks.create_wredis_client", return_value=fake_redis):
        recorder.record_progress(0, trial=fake_trial, value=0.84)

    trials_saved = json.loads(fake_redis.kv["study:study-hist-01:trials"][0])
    assert trials_saved == [  # nosec B101
        {
            "trial": 0,
            "trial_number": 0,
            "value": 0.84,
            "fitness": 0.84,
            "state": "COMPLETE",
            "params": {"lr0": 0.005},
        }
    ]
    prog_saved = json.loads(fake_redis.kv["study:study-hist-01:progress"][0])
    assert prog_saved["current_trial"] == 1  # nosec B101
    assert prog_saved["trial_number"] == 0  # nosec B101
    assert prog_saved["best_fitness"] == 0.84  # nosec B101

    fake_celery = MagicMock()
    fake_celery.conf.broker_url = "redis://localhost:23437/0"
    obj = to.OptunaTrialObjective(celery_app=fake_celery, full_config={"study_id": "study-hist-01"})
    built_cfg = obj._build_trial_config(fake_trial)
    assert built_cfg["trial_number"] == 0  # nosec B101
    assert built_cfg["trial_id"] == "0"  # nosec B101

    fake_inspector = MagicMock()
    fake_inspector.active_queues.return_value = {
        "celery@NAS_Train_service": [{"name": "managers"}],
        "celery@neuralforge-manager-0": [{"name": "managers"}],
        "celery@mgr-custom": [{"name": "managers"}],
        "celery@invoker-node-01": [{"name": "gpus_high"}, {"name": "192.168.10.68"}],
    }
    fake_celery.control.inspect.return_value = fake_inspector
    fake_redis.set("study:study-scoped:cancel", "1")
    job = FakeAsyncJob(job_id="job-scoped-1", ready_sequence=[False])
    with pytest.raises(sc.StudyCancelledError):
        qc.wait_for_result(job, redis_client=fake_redis, study_id="study-scoped", celery_app=fake_celery)

    fake_celery.control.revoke.assert_called_once_with(
        "job-scoped-1",
        terminate=True,
        signal="SIGTERM",
        destination=["celery@invoker-node-01"],
    )


def test_v126_sqlite_fallback_thread_safety(tmp_path, monkeypatch):
    """Validates v1.2.6 concurrent SQLite fallback initialization does not race on CREATE TABLE studies."""
    import concurrent.futures

    uo, _, _, _, _ = _ensure_real_manager_modules()
    sqlite_file = tmp_path / "concurrent_optuna.db"
    monkeypatch.setenv("OPTUNA_DB_URL", "postgresql://postgres:bad@127.0.0.1:1/nonexistent")
    monkeypatch.setenv("OPTUNA_SQLITE_PATH", str(sqlite_file))

    def _init_worker():
        return uo._init_optuna_storage()

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_init_worker) for _ in range(6)]
        storages = [f.result(timeout=15) for f in futures]

    assert len(storages) == 6  # nosec B101
    assert sqlite_file.exists()  # nosec B101
