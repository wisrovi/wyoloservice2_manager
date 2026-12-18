# Changelog - Orchestrator Manager

## [1.2.6] - 2026-12-11
### Fixed
- **Thread-Safe Optuna SQLite Fallback (`app/user_orchestrator.py`):**
  - Protected SQLite fallback initialization (`_init_optuna_storage`) with a module-level `threading.Lock()` (`_OPTUNA_SQLITE_LOCK`) and `connect_args={"timeout": 30}`, serializing `optuna.create_study(..., study_name="test_connection", load_if_exists=True)` so concurrent `-P threads` tasks never race on `CREATE TABLE studies` (`sqlite3.OperationalError: table studies already exists`).
- Bumped Manager version to `v1.2.6`.

## [1.2.5] - 2026-12-02
### Fixed
- **Trial Metadata Injection & Active Queue Diagnostics (`app/utils/trial_objective.py`):**
  - Injected `trial_config["trial_number"] = trial.number` and `trial_config["trial_id"] = str(trial.number)` before dispatching `tasks.train_on_gpu_simple`, and logged a clear warning when `check_queue_active` detects no online consumers on the target queue.
- **Revoked Task Detection & Rich Trial History Telemetry (`app/utils/study_callbacks.py`):**
  - Extended `is_study_cancelled` to inspect `celery-task-meta-{study_id}` in Redis and return `True` when `"status"` is `"REVOKED"`.
  - Enhanced `StudyProgressRecorder.record_progress` to append completed trial summaries (`trial`, `trial_number`, `value`, `fitness`, `state`, `params`) to `study:{study_id}:trials` (`ex=604800`) and include `current_trial`, `trial_number`, and `best_fitness` in `study:{study_id}:progress`.
- **Invoker-Scoped Task Revocation (`app/utils/queue_checker.py`):**
  - Inspected active worker queues prior to calling `celery_app.control.revoke(..., terminate=True)` and passed `destination=invoker_workers` (excluding `NAS_Train_service`, `neuralforge-manager`, and `managers`-queue workers) so thread-pool manager workers never receive `terminate=True`.
- **Manager UI Database Default (`UI/main.py`):**
  - Aligned default PostgreSQL database name from `optuna_db` to `os.getenv("POSTGRES_DB", "wyoloservice")`.
- Bumped Manager version to `v1.2.5`.

## [1.2.4] - 2026-12-01
### Fixed
- **Optuna Storage Resolution & Safe SQLite Fallback (`app/user_orchestrator.py`):**
  - Prioritized `OPTUNA_DB_URL` environment variable when configured, defaulted PostgreSQL database name to `os.getenv("POSTGRES_DB", "wyoloservice")`, and updated the SQLite fallback path to `/tmp/optuna_study.db` (automatically creating parent directories instead of failing on missing `/src/optuna_study.db`).
- **Case-Insensitive Sampler Aliases (`resolve_optuna_sampler`):**
  - Normalized sampler strings case-insensitively (`tpe` / `tpesampler` -> `TPESampler`, `cmaes` / `cmaessampler` -> `CmaEsSampler`, `random` / `randomsampler` -> `RandomSampler`).
- **Per-Run Progress Tracking (`StudyProgressRecorder`):**
  - Tracked per-run completed trials via `run_completed_trials` starting at `0` for each `manage_study` invocation so reusing `study_name` across runs never corrupts `completed_trials` or `eta`.
- **End-to-End Study Cancellation & `active_trial` Cleanup:**
  - Checked `study:{study_id}:cancel` and `study:{study_id}:cancelled` before optimization starts, prior to each retry in `OptunaTrialObjective`, and every second inside `wait_for_result` (`queue_checker.py`).
  - Set `task:{job.id}:cancel = "1"`, revoked active Celery trial tasks with `terminate=True`, stopped the Optuna study, returned `{"status": "cancelled", "study_name": ..., "best_params": {}, "best_value": 0.0}` safely when 0 trials completed, and guaranteed `study:{study_id}:active_trial` cleanup in a `finally:` block.
- **All-Trials-Failed Detection & Error Reporting:**
  - Tracked `succeeded_in_run` on `OptunaTrialObjective`, persisted failure details to `study:{study_id}:error` in Redis, and raised `RuntimeError(f"All trials failed for study {study_id}: {last_error}")` when zero trials succeed in the current run instead of returning fake `0.0` or stale prior-run metrics.
  - Migrated all direct `redis` client imports across Manager orchestrator, callbacks, trial objective, and UI modules to corporate `wredis` (`wredis==1.1.1` / `RedisHashManager`).
- Bumped Manager version to `v1.2.4`.

## [2.2.0] - 2026-11-06
### Added
- **WPipe Architecture & Quality Compliance:** Fully migrated manager service to standard WPipe microservice architecture:
  - Created declarative `app/pipelines.py` with `manager_study_pipeline` and `manage_study_step`.
  - Created typed Data Transfer Objects under `app/dto/` (`study_dto.py`).
  - Created standard service entrypoint `app/main.py`.
  - Modularized `user_orchestrator.py` into dedicated Single Responsibility Principle modules under `app/utils/` (`config_resolver.py`, `search_space_parser.py`, `queue_checker.py`, `study_callbacks.py`, `trial_objective.py`).
  - Extracted nested function closures (`objective`, `record_progress`, `check_cancel_callback`) into clean callable classes.
  - Strictly pinned external dependencies in `requirements.txt` (Rule 15).
  - Co-located unit test suite in `app/tests/` (Rule 16) and verified 100% dockerized test pass rate.

## [2.1.0] - 2026-11-03
### Added
- Implemented smart defaults engine in `user_orchestrator.py` (`resolve_study_configuration` and `resolve_style`), automatically resolving vision task styles (`detect`, `segment`, `classify`, `pose`, `obb`) and mapping them to their corresponding Optuna fitness objective metrics (`mAP50-95(B)`, `mAP50-95(M)`, `accuracy_top1`, `mAP50-95(P)`).
- Added automatic resolution for minimal YAML configurations: default `direction: "maximize"`, default `sampler: "TPESampler"`, default `algorithm: "optuna"`, default `train.batch: -1` (AutoBatch), and timestamped fallback study names.
- Added comprehensive unit tests in `tests/test_defaults_resolution.py` verifying smart defaults, task style resolution, and user override preservation.

## [2.0.1] - 2026-10-29
### Fixed
- Fixed trial counter overflow in `record_progress` within `user_orchestrator.py` by capping `completed` trials to `n_trials`, preventing distorted progress metrics (e.g. `20 / 7 trials`).

## [1.2.1] - 2026-10-28
### Fixed
- Enhanced worker queue resolution to inspect root-level `debug`, `sweeper.target_worker_queue`, and root `target_worker_queue` alongside `sweeper.debug`, preventing private worker tasks from unintentionally falling back to public queues.

## [1.2.0] - 2026-05-27
### Added
- Integrated **Optuna** persistence for relational databases.
- Multi-user registry support for task attribution.
- New marketing landing page.
