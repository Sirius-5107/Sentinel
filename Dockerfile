FROM ghcr.io/astral-sh/uv:0.9.18 AS uv
FROM python:3.13-slim

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE alembic.ini ./
COPY alembic ./alembic
COPY configs ./configs
COPY sentinel ./sentinel
COPY sentinel_core ./sentinel_core
RUN uv sync --locked --no-dev --no-editable \
    && useradd --uid 10001 --no-create-home sentinel \
    && install -d -o sentinel -g sentinel /var/lib/sentinel
ENV PATH="/app/.venv/bin:$PATH"
USER sentinel
CMD ["uvicorn", "sentinel.api.app:app", "--host", "0.0.0.0", "--no-access-log", "--no-proxy-headers"]
