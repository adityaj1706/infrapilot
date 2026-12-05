# One image for the API, the worker and the one-shot migrate job (docker-compose.yml).
#
# Same pinned base as the sandbox (multi-arch index of python:3.12-slim, resolved
# 2026-11-27), but this image builds for the host's own architecture: on Apple
# Silicon it runs natively; only the sandbox image needs amd64 emulation.
ARG BASE_IMAGE=python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
FROM ${BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, in their own layer: a source change does not reinstall them.
# The list comes straight from pyproject.toml (ranges, not a lock: the same
# resolution CI does with `pip install -e backend[dev]`, minus the dev extras).
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && pip install --root-user-action=ignore -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

# The source runs from /app (PYTHONPATH), not from site-packages, so the Jinja2
# templates, the replay recordings and the Alembic migrations are where the code
# expects them.
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

RUN useradd --uid 10002 --no-create-home --shell /usr/sbin/nologin infrapilot
USER 10002

# docker-compose.yml sets the command per service (api, worker, migrate).
CMD ["python", "-m", "uvicorn", "--factory", "app.api.main:create_app", "--host", "0.0.0.0", "--port", "8000"]
