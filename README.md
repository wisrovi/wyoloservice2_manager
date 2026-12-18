<p align="center">
  <a href="https://linkedin.com/in/wisrovi-rodriguez"><img src="https://img.shields.io/badge/LinkedIn-0077B5?style=for-the-badge&logo=linkedin&logoColor=white" alt="LinkedIn" /></a>
  <a href="https://wisrovi.dev"><img src="https://img.shields.io/badge/Author-wisrovi.dev-111827?style=for-the-badge&logo=google-chrome&logoColor=white" alt="Portal" /></a>
  <a href="https://orcid.org/0009-0005-0710-1861"><img src="https://img.shields.io/badge/ORCID-0009--0005--0710--1861-A6CE39?style=for-the-badge&logo=orcid&logoColor=white" alt="ORCID" /></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge" alt="License" /></a>
  <img src="https://img.shields.io/badge/version-v1.2.6-blue.svg?style=for-the-badge" alt="Version" />
</p>

# Orchestrator Manager

> The genetic algorithm brain powered by Optuna for hyperparameter evolution.

## Key Features
- **High Performance**: Native parallelism and efficient memory management.
- **Concurrency**: Uses Celery's threads pool with a concurrency of 10 to manage multiple studies in parallel without high memory overhead.
- **Enterprise Security**: Scanned with Bandit, zero exposed credentials.
- **Clean Code**: Pylint score > 9.5 across all Python modules.
- **Resiliency**: Built-in retry mechanisms and state recovery.
- **Reliability for Long Training & Dynamic Timeouts**: Configured with a 7-day (`604,800s`) Celery Redis visibility timeout and dynamic `2.0x` Redis study metadata TTLs (`resolve_redis_ttl_seconds`) scaled from optional `train.time` (in hours, defaulting to a `12.0h` base -> `24h` TTL while preserving epoch-based training when `train.time` is omitted).

## Technical Stack & Key Libraries
- **Language & Runtime:** Python 3.10
- **Distributed Task Execution:** Celery (Redis broker & result backend)
- **Hyperparameter Optimization:** Optuna (TPESampler, RandomSampler, CmaEsSampler, MedianPruner, HyperbandPruner)
- **Database & Persistence:** PostgreSQL via SQLAlchemy and Optuna RDBStorage (`wyoloservice`)
- **Telemetry & Validation:** Corporate `wredis` (`RedisHashManager`), PyYAML, Pydantic, Rich

## Running Tests
To run the unit tests in a clean and isolated Docker container:
```bash
bash run_tests.sh
```

To calculate code coverage using `pytest-cov` inside Docker:
```bash
bash coverage.sh
```

## Architecture & Workflow

```mermaid
graph TD;
    A[Client Request] -->|REST/Web| B(Orchestrator Manager);
    B -->|Processing| C[(Local Cache/DB)];
    C --> D[Result Output];
```

## Installation & Setup
```bash
git clone <repository_url>
cd wyoloservice2_manager
# Create virtual environment if applicable
python3 -m venv .venv
source .venv/bin/activate
# Install dependencies
make install || pip install -r requirements.txt
```

## Configuration
Configuration is managed via `control_host.env` and `config.yaml` files. Never commit secrets directly to the codebase.

## Usage
```bash
# Start the service
make start_all || docker-compose up -d
```

---

## 📜 Changelog & Version History

### Version 2.0.0 (Current Release) - 2026-07-03
*   **Optuna study cancellation listener:** Added capability to poll Redis cancellation keys and safely stop Optuna trial loops using `study.stop()`.
*   **Decoupled database transactions:** Improved connection pool resilience when writing study trials to PostgreSQL.

### Version 1.0.0 (Initial Release) - 2026-02-10
*   Optuna manager worker pulling optimization studies from FastAPI REST queue.

---

---

## 👤 Author & Afiliación Official

* **William Steve Rodriguez Villamizar (Wisrovi)**
* **Cargo:** Principal AI Engineer & Applied AI Solutions Architect | Scientific Researcher
* 📧 **Email:** [wisrovi.rodriguez@gmail.com](mailto:wisrovi.rodriguez@gmail.com)
* 🌐 **Portal Official:** [wisrovi.dev](https://wisrovi.dev)
* 💼 **LinkedIn:** [wisrovi-rodriguez](https://www.linkedin.com/in/wisrovi-rodriguez/)
* 🆔 **ORCID:** [0009-0005-0710-1861](https://orcid.org/0009-0005-0710-1861)
* 📦 **PyPI:** [pypi.org/user/wisrovi/](https://pypi.org/user/wisrovi/)
* 🐙 **GitHub:** [@wisrovi](https://github.com/wisrovi)


## Licensing and Usage

This project uses a **PolyForm Noncommercial License** model:
- **Community/Research**: Licensed under the PolyForm Noncommercial. See [LICENSE](LICENSE).
- **Commercial**: Requires a commercial license. See [COMMERCIAL.md](COMMERCIAL.md) for details.

### Academic Research
If you use this project in academic research, you are required to cite this repository using the provided `CITATION.cff` and notify the author with a link to your publication.


## Changelog
- **v1.2.6 (2026-12-11)**: Protected `_init_optuna_storage` SQLite fallback initialization with `_OPTUNA_SQLITE_LOCK` (`threading.Lock`) and `timeout=30` in `app/user_orchestrator.py` to prevent concurrent `CREATE TABLE studies` race conditions on thread-pool Celery workers.
- **v1.2.5 (2026-12-02)**: Injected `trial_number` and `trial_id` into dispatched worker trial configs (`trial_objective.py`) with active-queue warning diagnostics, extended `is_study_cancelled` to detect `REVOKED` status in `celery-task-meta-{study_id}`, enriched `StudyProgressRecorder.record_progress` to persist completed trial records to `study:{study_id}:trials` (`ex=604800`) and include `current_trial`/`trial_number`/`best_fitness` in `study:{study_id}:progress`, scoped `celery_app.control.revoke(..., terminate=True)` strictly to `destination=invoker_workers` (excluding `NAS_Train_service`, `neuralforge-manager`, and `managers`-queue workers), and updated `UI/main.py` default PostgreSQL database to `POSTGRES_DB=wyoloservice`.
- **v1.2.4 (2026-12-01)**: Honored `OPTUNA_DB_URL` and `POSTGRES_DB` (default `wyoloservice`) with safe SQLite fallback to `/tmp/optuna_study.db`, added case-insensitive sampler aliases (`tpe`/`TPESampler`, `cmaes`/`CmaEsSampler`, `random`/`RandomSampler`), tracked per-run completed trial counts (`run_completed_trials`) in `StudyProgressRecorder`, implemented end-to-end cancellation (`study:{id}:cancel` / `study:{id}:cancelled`) revoking worker tasks (`terminate=True`) and cleaning up `active_trial` safely even with 0 completed trials, guaranteed `study:{id}:active_trial` deletion in `finally:`, and raised explicit `RuntimeError("All trials failed for study ...")` with `study:{id}:error` Redis persistence when zero trials succeed in the current run.
- **v2.2.0**: Migrated manager service to standard WPipe microservice architecture with declarative `pipelines.py`, typed `dto/` packages, and modularized SRP utilities in `app/utils/` (`config_resolver.py`, `search_space_parser.py`, `queue_checker.py`, `study_callbacks.py`, `trial_objective.py`). Pinned all dependencies in `requirements.txt` and co-located unit test suite in `app/tests/`.
- **v2.1.0**: Added smart defaults resolution engine (`resolve_study_configuration` and `resolve_style`) in `user_orchestrator.py` mapping vision task styles to Optuna fitness metrics, and auto-resolving minimal YAML training configs.
- **v2.0.1**: Fixed trial counter overflow in Optuna sweeper progress recording by capping completed trials to configured maximum `n_trials`.
- **v1.2.1**: Enhanced worker queue resolution supporting root-level and sweeper-level `debug` and `target_worker_queue` for guaranteed private node execution.
- Bumped version due to License update to PolyForm Noncommercial and Dual Licensing model.
