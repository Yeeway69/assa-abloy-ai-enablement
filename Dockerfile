FROM python:3.12-slim

ARG GIT_COMMIT=unknown
ARG CODE_COMMIT=unknown

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    UV_SYSTEM_PYTHON=1 \
    ACCESSCORE_GIT_COMMIT=${GIT_COMMIT} \
    ACCESSCORE_CODE_COMMIT=${CODE_COMMIT}

WORKDIR /app

# Install uv for fast, deterministic lockfile installs
COPY --from=ghcr.io/astral-sh/uv:0.11.6 /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY config ./config
COPY evals ./evals

RUN uv sync --frozen --no-dev --no-editable

# Run as non-root user (least privilege)
RUN useradd --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /app/data && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD [".venv/bin/uvicorn", "accesscore.api:app", "--host", "0.0.0.0", "--port", "8000"]
