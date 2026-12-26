#!/bin/sh
# Django on a server. As in docker/prod/django, a release migrates the database and
# uploads static files once, before this starts.
set -eu
cd /code
python docker/prod/django/check_worker_recovery.py
exec gunicorn evalai.wsgi:application --bind 0.0.0.0:8000 \
    --workers "${UWSGI_PROCESSES:-2}" --threads 4 --timeout 120 --keep-alive 15 \
    --max-requests 1500 --max-requests-jitter 300 --worker-tmp-dir /dev/shm \
    --no-control-socket
