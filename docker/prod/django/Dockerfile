# Stage 1: Build stage with all build dependencies
FROM python:3.9.21-slim-bookworm AS builder

# Fast dependency installs via uv (drop-in for pip); the binary lives at /uv in
# the builder stage only and is never copied into the runtime image.
COPY --from=ghcr.io/astral-sh/uv:0.12.9@sha256:8b940d3a9d65bed080436972241af2e21c84b5e8c9193f7014ed71479ee795ff /uv /uv

# uv reads its own env, not pip's: match the previous pip timeout and pin the
# build backend so legacy sdists (e.g. django-allauth) build under modern uv.
ENV UV_HTTP_TIMEOUT=100 \
    UV_HTTP_CONNECT_TIMEOUT=100 \
    UV_BUILD_CONSTRAINT=/code/requirements/uv-build-constraints.txt

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=100

# Install build dependencies only
# Add retry logic and --fix-missing to handle transient network issues
# Fix any broken dependencies first (from partial installs)
RUN apt-get update && \
    apt --fix-broken install -y || true && \
    (apt-get install -y --no-install-recommends --fix-missing \
    build-essential \
    libpq-dev \
    libcurl4-openssl-dev \
    libssl-dev \
    libjpeg-dev \
    zlib1g-dev \
    libpng-dev \
    libtiff-dev \
    libfreetype6-dev \
    liblcms2-dev \
    libwebp-dev \
    || (apt-get update && \
        apt --fix-broken install -y || true && \
        apt-get install -y --no-install-recommends --fix-missing \
        build-essential \
        libpq-dev \
        libcurl4-openssl-dev \
        libssl-dev \
        libjpeg-dev \
        zlib1g-dev \
        libpng-dev \
        libtiff-dev \
        libfreetype6-dev \
        liblcms2-dev \
        libwebp-dev)) && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /code

# Copy requirements first for better layer caching
COPY requirements/ /code/requirements/

# Install Python dependencies with BuildKit cache mount
# Note: BuildKit cache mount persists outside container, but we clean internal cache for final image size
RUN --mount=type=cache,target=/root/.cache/pip \
    /uv pip install --system --no-cache -r requirements/prod.txt && \
    # Clean up pip cache and Python bytecode (directories first, then files)
    rm -rf /root/.cache/pip && \
    find /usr/local/lib/python3.9/site-packages -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true && \
    find /usr/local/lib/python3.9/site-packages \( -name "*.pyc" -o -name "*.pyo" \) -delete 2>/dev/null || true

# Stage 2: Runtime stage - minimal dependencies only
FROM python:3.9.21-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

# The base image is a fixed release, so its system packages age. Install Debian's
# security updates for them on every build.
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/*

# Install runtime dependencies (apt-get handles multi-arch automatically)
# Add retry logic and --fix-missing to handle transient network issues
# Fix any broken dependencies first (from partial installs)
RUN apt-get update && \
    apt --fix-broken install -y || true && \
    (apt-get install -y --no-install-recommends --fix-missing \
    libpq5 \
    libcurl4 \
    libjpeg62-turbo \
    zlib1g \
    libpng16-16 \
    libtiff6 \
    libfreetype6 \
    liblcms2-2 \
    libwebp7 \
    || (apt-get update && \
        apt --fix-broken install -y || true && \
        apt-get install -y --no-install-recommends --fix-missing \
        libpq5 \
        libcurl4 \
        libjpeg62-turbo \
        zlib1g \
        libpng16-16 \
        libtiff6 \
        libfreetype6 \
        liblcms2-2 \
        libwebp7)) && \
    rm -rf /var/lib/apt/lists/* && \
    rm -rf /var/cache/apt/*

WORKDIR /code

# Match worker images by passing the same value as ECS submission_worker builds.
ARG EVALAI_GIT_REVISION=unknown
ENV EVALAI_GIT_REVISION=${EVALAI_GIT_REVISION}

# Copy installed packages from builder stage
COPY --from=builder /usr/local/lib/python3.9/site-packages /usr/local/lib/python3.9/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Amazon's public certificates, for deploy/website/prepare_database.py. The
# website's servers use the copy in their own image. The worker images have the
# same line: change the checksum in all of them together.
ADD --checksum=sha256:b1711d12bae51838581281e23b6cb97b1074016873b4dafc80ed14002462dd77 --chmod=0444 \
    https://truststore.pki.rds.amazonaws.com/us-east-1/us-east-1-bundle.pem \
    /etc/evalai-rds-ca.pem

# Copy application code
COPY . /code/

CMD ["sh", "/code/docker/prod/django/container-start.sh"]
