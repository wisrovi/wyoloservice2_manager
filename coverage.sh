#!/bin/bash
# Calculates test coverage inside a Docker container
echo "Calculating test coverage in Docker container..."
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/app:/app/app -v "$(pwd):/app" -w /app python:3.10-slim bash -c "pip install --no-cache-dir pytest pytest-cov pydantic wpipe pyyaml optuna celery redis wredis==1.1.1 sqlalchemy && pytest --cov=app --cov-report=term-missing tests/"
