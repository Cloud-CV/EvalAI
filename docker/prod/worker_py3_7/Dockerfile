# Stage 1: Build stage with all build dependencies
FROM python:3.7-slim-bookworm AS builder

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

# Install all build dependencies
# Add retry logic and --fix-missing to handle transient network issues
# Fix any broken dependencies first (from partial installs)
RUN apt-get update && \
    apt --fix-broken install -y || true && \
    (apt-get install -y --no-install-recommends --fix-missing \
     build-essential \
     python3-dev \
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
     default-jre-headless \
     git \
     cmake \
     libeigen3-dev \
     libboost-python-dev \
     libopencv-dev \
     python3-opencv \
     libgmp-dev \
     libcgal-qt5-dev \
     swig \
     || (apt-get update && \
         apt --fix-broken install -y || true && \
         apt-get install -y --no-install-recommends --fix-missing \
         build-essential \
         python3-dev \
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
         default-jre-headless \
         git \
         cmake \
         libeigen3-dev \
         libboost-python-dev \
         libopencv-dev \
         python3-opencv \
         libgmp-dev \
         libcgal-qt5-dev \
         swig)) && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /code

# Copy requirements first for better layer caching
COPY requirements/ /code/requirements/

# PyJWT>=2.10 requires Python 3.9+; pin a 3.7-compatible release for worker builds.
# dnspython>=2.4 requires Python 3.8+; pin a 3.7-compatible release for worker builds.
# Pillow>=10 requires Python 3.8+; 9.5.0 is the last release for 3.7.
RUN sed -i 's/^PyJWT==.*/PyJWT==2.8.0/' /code/requirements/common.txt && \
    sed -i 's/^dnspython==.*/dnspython==2.3.0/' /code/requirements/common.txt && \
    sed -i 's/^Pillow==.*/Pillow==9.5.0/' /code/requirements/common.txt

# Install Python dependencies with BuildKit cache mount
RUN --mount=type=cache,target=/root/.cache/pip \
    /uv pip install --system --no-cache -U cffi service_identity cython==0.29.36 numpy==1.18.1 && \
    /uv pip install --system --no-cache -r requirements/prod.txt && \
    /uv pip install --system --no-cache -r requirements/worker_py3_7.txt && \
    # Clean up pip cache and Python bytecode (directories first, then files)
    rm -rf /root/.cache/pip && \
    find /usr/local/lib/python3.7/site-packages -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true && \
    find /usr/local/lib/python3.7/site-packages \( -name "*.pyc" -o -name "*.pyo" \) -delete 2>/dev/null || true

# Collect OpenCV runtime libraries to architecture-independent location
# This allows multi-arch builds (amd64/arm64)
RUN mkdir -p /runtime-libs && \
    cp -P /usr/lib/*/libopencv* /runtime-libs/ 2>/dev/null || true && \
    cp -P /usr/lib/*/libilmbase* /runtime-libs/ 2>/dev/null || true && \
    cp -P /usr/lib/*/libopenexr* /runtime-libs/ 2>/dev/null || true && \
    cp -P /usr/lib/*/libImath* /runtime-libs/ 2>/dev/null || true && \
    cp -P /usr/lib/*/libIex* /runtime-libs/ 2>/dev/null || true && \
    cp -P /usr/lib/*/libIlmThread* /runtime-libs/ 2>/dev/null || true && \
    cp -P /usr/lib/*/libHalf* /runtime-libs/ 2>/dev/null || true

# Stage 2: Minimal runtime stage (Python 3.7 not available in distroless, use optimized slim)
FROM python:3.7-slim-bookworm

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
# Note: We copy OpenCV libs from builder to avoid python3-opencv dependency issues
# Add retry logic and --fix-missing to handle transient network issues
# Fix any broken dependencies first (from partial installs)
RUN apt-get update && \
    apt --fix-broken install -y || true && \
    (apt-get install -y --no-install-recommends --fix-missing \
    default-jre-headless \
    libpq5 \
    libcurl4 \
    libjpeg62-turbo \
    zlib1g \
    libpng16-16 \
    libtiff6 \
    libfreetype6 \
    liblcms2-2 \
    libwebp7 \
    libgmp10 \
    libgl1 \
    libglib2.0-0 \
    || (apt-get update && \
        apt --fix-broken install -y || true && \
        apt-get install -y --no-install-recommends --fix-missing \
        default-jre-headless \
        libpq5 \
        libcurl4 \
        libjpeg62-turbo \
        zlib1g \
        libpng16-16 \
        libtiff6 \
        libfreetype6 \
        liblcms2-2 \
        libwebp7 \
        libgmp10 \
        libgl1 \
        libglib2.0-0)) && \
    rm -rf /var/lib/apt/lists/* && \
    rm -rf /var/cache/apt/*

WORKDIR /code

ARG EVALAI_GIT_REVISION=unknown
ENV EVALAI_GIT_REVISION=${EVALAI_GIT_REVISION}

# Copy installed packages from builder stage
COPY --from=builder /usr/local/lib/python3.7/site-packages /usr/local/lib/python3.7/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy OpenCV libraries from builder (architecture-independent path)
COPY --from=builder /runtime-libs/ /usr/local/lib/
RUN ldconfig

# Force every runtime pip invocation (challenge requirements.txt and the
# evaluation_script __init__.py install() helper) to honor the worker's pinned
# core dependency stack, preventing numpy/scipy ABI breakage.
ENV PIP_CONSTRAINT=/code/requirements/worker_py3_7.txt \
    PIP_BUILD_CONSTRAINT=/code/requirements/worker_py3_7.txt

# Keep deployment env files, certificates and local credentials out of workers.
COPY scripts/__init__.py /code/scripts/
COPY scripts/workers/*.py /code/scripts/workers/
COPY apps/ /code/apps/
COPY evalai/ /code/evalai/
COPY middleware/ /code/middleware/
COPY settings/ /code/settings/
COPY requirements/ /code/requirements/
RUN test -x /usr/bin/setpriv

# Amazon's public certificates, so the database gets the password only after it
# proves who it is. If Amazon changes the file the build stops: check the new
# file, then update the checksum in all three worker images and docker/prod/django.
# --chmod also applies to a folder that ADD creates, so this is not in one.
ADD --checksum=sha256:b1711d12bae51838581281e23b6cb97b1074016873b4dafc80ed14002462dd77 --chmod=0444 \
    https://truststore.pki.rds.amazonaws.com/us-east-1/us-east-1-bundle.pem \
    /etc/evalai-rds-ca.pem
ENV RDS_SSL_ROOT_CERT=/etc/evalai-rds-ca.pem

CMD ["python", "-m", "scripts.workers.submission_worker"]
