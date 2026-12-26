# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.12.9@sha256:8b940d3a9d65bed080436972241af2e21c84b5e8c9193f7014ed71479ee795ff AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS base
FROM base AS deps
COPY --from=uv /uv /usr/local/bin/uv
COPY runtime/cli.txt runtime/cli-package.txt /opt/client/
# Only the official login and submit commands are used. Install the original
# wheel without its obsolete pins, with the separately verified import set.
RUN --mount=type=cache,target=/root/.cache/uv uv venv /opt/venv && \
    uv pip install --python /opt/venv/bin/python --require-hashes -r /opt/client/cli.txt && \
    uv pip check --python /opt/venv/bin/python && \
    uv pip install --python /opt/venv/bin/python --no-deps --only-binary :all: --require-hashes -r /opt/client/cli-package.txt && \
    /opt/venv/bin/python -c 'from evalai.login import login; from evalai.challenges import submit'
FROM base AS cli
RUN python -m pip uninstall --yes pip && rm -rf /usr/local/lib/python3.12/ensurepip
COPY --from=deps /opt/venv /opt/venv
COPY local/submit.py /opt/client/submit.py
ENV HOME=/tmp/cli PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
ENTRYPOINT ["/opt/venv/bin/python", "-I", "/opt/client/submit.py"]
