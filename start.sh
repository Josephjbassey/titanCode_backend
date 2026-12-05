#!/bin/bash
set -e

echo "=========================================================="
echo "Starting TitanCode Backend Service"
echo "=========================================================="

# Step 1: Run Database Migrations
echo "--> [1/3] Running database migrations with Alembic..."
alembic upgrade head

# Step 2: Celery is off by default on the web service so an idle worker
# does not burn Upstash Redis commands. Set START_CELERY_WORKER=true to
# run a worker in this container again (use a quieter celery_app config).
# celery -A app.core.celery_app worker --loglevel=info -Q default,notifications,dead_letter --concurrency=${CELERY_CONCURRENCY:-1} &
CELERY_PID=""
if [ "${START_CELERY_WORKER:-false}" = "true" ]; then
  echo "--> [2/3] Starting background Celery worker..."
  celery -A app.core.celery_app worker --loglevel=info -Q default,notifications,dead_letter --concurrency=${CELERY_CONCURRENCY:-1} --without-gossip --without-mingle --without-heartbeat &
  CELERY_PID=$!
  echo "--> Celery worker started with PID $CELERY_PID"
else
  echo "--> [2/3] Skipping Celery worker (START_CELERY_WORKER=${START_CELERY_WORKER:-false})."
fi

# Trap container termination to stop Celery cleanly when it was started
cleanup() {
  if [ -n "${CELERY_PID}" ]; then
    echo "--> Stopping background Celery worker (PID: $CELERY_PID)..."
    kill -TERM "$CELERY_PID" 2>/dev/null || true
    wait "$CELERY_PID" 2>/dev/null || true
  fi
}
trap cleanup SIGTERM SIGINT EXIT

# Step 3: Start Gunicorn + Uvicorn in the foreground
echo "--> [3/3] Starting Gunicorn server on port ${PORT:-8000}..."
exec gunicorn main:app -w ${WEB_CONCURRENCY:-1} -k uvicorn.workers.UvicornWorker --bind 0.0.0.0:${PORT:-8000}
