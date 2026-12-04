# Image for everything Python: the read API, migrations, sample import, evaluation, tests.
# Build context is the repository root (see docker-compose.yml), so the image mirrors the
# repository layout: /app/backend and /app/fixtures.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH="/opt/venv/bin:$PATH"

RUN pip install --no-cache-dir uv==0.12.10

WORKDIR /app/backend

# Dependencies first, exactly as locked, so editing source does not reinstall them.
COPY demo/backend/pyproject.toml demo/backend/uv.lock ./
RUN uv sync --frozen --no-install-project

COPY demo/backend/ ./
COPY demo/fixtures/ /app/fixtures/
RUN uv sync --frozen

RUN useradd --uid 10001 --create-home app
USER app

EXPOSE 8000
CMD ["uvicorn", "arbscan.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
