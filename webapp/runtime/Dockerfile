# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.12.9@sha256:8b940d3a9d65bed080436972241af2e21c84b5e8c9193f7014ed71479ee795ff AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /code
FROM base AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
COPY webapp/runtime/requirements.txt /tmp/
RUN --mount=type=cache,target=/root/.cache/uv uv venv /opt/venv && \
    uv pip install --python /opt/venv/bin/python --require-hashes -r /tmp/requirements.txt && \
    uv pip check --python /opt/venv/bin/python

FROM base AS web
COPY --from=dependencies /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH="/code/webapp/backend:/code/webapp:/code" \
    DJANGO_SETTINGS_MODULE=nextweb.local_settings
# The browser runtime never installs packages from challenges.
RUN /usr/local/bin/python -m pip uninstall --yes pip && rm -rf /usr/local/lib/python3.12/ensurepip
RUN groupadd -g 10001 evalai && useradd --create-home -u 10001 -g evalai evalai && \
    install -d -m 0755 -o evalai -g evalai /var/lib/nextweb /code/media /code/static
COPY webapp/runtime/cli-package.txt /opt/cli-package.txt
COPY manage.py ./
COPY apps/ apps/
COPY evalai/ evalai/
COPY settings/ settings/
COPY scripts/seed.py scripts/seed.py
COPY examples/ examples/
COPY webapp/runtime/prepare.py /tmp/
RUN touch /code/.image-build && python /tmp/prepare.py && rm /code/.image-build
COPY webapp/backend/ webapp/backend/
COPY webapp/local/ webapp/local/
USER evalai
CMD ["sh","webapp/local/boot.sh"]
# Test-only stage. Apply the compatibility changes documented in VERIFICATION.md to the disposable copy.
FROM web AS contracts
USER root
COPY --from=uv /uv /usr/local/bin/uv
COPY webapp/runtime/tests.txt /tmp/
RUN --mount=type=cache,target=/root/.cache/uv uv pip install --python /opt/venv/bin/python --require-hashes -r /tmp/tests.txt && \
    uv pip check --python /opt/venv/bin/python
# The isolated, offline worker test uses --user. Allow that option only in
# this disposable stage, using the pinned installer in its own venv.
RUN sed -i 's/^include-system-site-packages = false$/include-system-site-packages = true/' /opt/venv/pyvenv.cfg
COPY --chown=10001:10001 tests/ tests/
# Several tests read the deployment files and scripts.
COPY scripts/ scripts/
COPY deploy/ deploy/
COPY docker/ docker/
COPY requirements/ requirements/
COPY .github/workflows/ .github/workflows/
COPY docker-compose-production.yml docker-compose-staging.yml ./
COPY webapp/runtime/contract_settings.py settings/test.py
# Legacy fixtures write beneath "mocked" and read the worker's versioned pip constraints.
RUN install -d -m 0755 -o evalai -g evalai /code/mocked && \
    install -m 0644 -o evalai -g evalai /dev/null /code/django.log && \
    uv pip freeze --python /opt/venv/bin/python > requirements/worker_py3_12.txt
COPY frontend/src/images/logo.png frontend/src/images/rocket.png frontend/src/images/
COPY webapp/runtime/worker_fixture.py webapp/runtime/adapt_tests.py /opt/contracts/
RUN touch /code/.contract-build && python /opt/contracts/adapt_tests.py && rm /code/.contract-build
USER evalai

FROM web AS release

# The staging server. The build adapts the release files in deploy/website to this
# image, because a server starts from the copies inside it.
FROM web AS server
USER root
ARG EVALAI_GIT_REVISION=unknown
ENV EVALAI_GIT_REVISION=${EVALAI_GIT_REVISION} \
    DJANGO_SETTINGS_MODULE=settings.staging
# The same line and checksum as in docker/prod/django/Dockerfile.
ADD --checksum=sha256:b1711d12bae51838581281e23b6cb97b1074016873b4dafc80ed14002462dd77 --chmod=0444 \
    https://truststore.pki.rds.amazonaws.com/us-east-1/us-east-1-bundle.pem \
    /etc/evalai-rds-ca.pem
COPY scripts/ scripts/
COPY docker/prod/ docker/prod/
COPY deploy/ deploy/
COPY webapp/deploy/ webapp/deploy/
# The example data and its accounts are for one computer only.
RUN rm -rf webapp/local && \
    mv settings/staging.py settings/staging_site.py && \
    cp webapp/deploy/settings.py settings/staging.py && \
    touch .image-build && python webapp/deploy/prepare.py && rm .image-build
USER evalai
CMD ["sh","webapp/deploy/django.sh"]
