# Build from a clean checkout at the repository root with BuildKit.
FROM python:3.9.21-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.9@sha256:8b940d3a9d65bed080436972241af2e21c84b5e8c9193f7014ed71479ee795ff /uv /uv
WORKDIR /code
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential libpq-dev libcurl4-openssl-dev libssl-dev \
    libjpeg-dev zlib1g-dev libpng-dev libtiff-dev libfreetype6-dev \
    liblcms2-dev libwebp-dev && rm -rf /var/lib/apt/lists/*
COPY requirements/ requirements/
ENV UV_BUILD_CONSTRAINT=/code/requirements/uv-build-constraints.txt
RUN /uv pip install --system --no-cache -r requirements/prod.txt

FROM python:3.9.21-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 libcurl4 libjpeg62-turbo zlib1g libpng16-16 libtiff6 \
    libfreetype6 liblcms2-2 libwebp7 && rm -rf /var/lib/apt/lists/*
COPY --from=builder /usr/local/lib/python3.9/site-packages/ /usr/local/lib/python3.9/site-packages/
COPY --from=builder /usr/local/bin/uwsgi /usr/local/bin/uwsgi
WORKDIR /code
COPY apps/ apps/
COPY middleware/ middleware/
COPY evalai/ evalai/
COPY settings/__init__.py settings/common.py settings/
COPY manage.py ./
# Only the host runs the credential reader. Never package it with the app.
COPY private_staging/__init__.py private_staging/runtime.py private_staging/settings.py \
    private_staging/urls.py private_staging/gate.py private_staging/storage.py private_staging/
COPY private_staging/docker/uwsgi.ini ./
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
RUN uwsgi --version && python -c "import django, psycopg2"
# The migration profile replaces this command with a plan only.
CMD ["sh", "-ec", "test \"$EVALAI_PROCESS\" = web && exec uwsgi --ini /code/uwsgi.ini"]
