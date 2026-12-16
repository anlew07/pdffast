# Build with BuildKit. "full" remains the default target.
FROM scratch AS source
COPY pdffast /pdffast
COPY configs /configs
COPY scripts /scripts

FROM python:3.12-slim-bookworm AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PDFFAST_PROJECT_ROOT=/app \
    PDFFAST_OUTPUT_ROOT=/data/outputs \
    PDFFAST_HOST=0.0.0.0 \
    PDFFAST_PORT=8010
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential git curl ca-certificates libgl1 libglib2.0-0 libgomp1 \
    libmagic1 poppler-utils fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "uv>=0.11,<0.12" \
    && mkdir -p /data/outputs

COPY runtimes/mineru/pyproject.toml runtimes/mineru/uv.lock ./runtimes/mineru/
RUN uv sync --project runtimes/mineru --frozen
COPY pyproject.toml uv.lock ./
EXPOSE 8010
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD curl -f http://127.0.0.1:8010/health || exit 1
CMD [".venv/bin/python", "-m", "pdffast.service"]

FROM base AS lean
RUN uv sync --frozen --no-install-project --extra service --extra runtime-rapidocr \
    && uv venv --python 3.12 runtimes/indra/.venv \
    && uv pip install --python runtimes/indra/.venv/bin/python "indra-ocr==1.1.2"
COPY --from=source / /app/
RUN uv pip install --python .venv/bin/python --no-deps .
ENV PDFFAST_PROVIDER_PROFILE=/app/configs/profiles/production.indra-triple.json \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
CMD [".venv/bin/python", "-m", "scripts.prepare_lean_runtime"]

FROM base AS full
RUN uv sync --frozen --no-install-project --extra service --extra runtime-main
COPY runtimes/marker/pyproject.toml runtimes/marker/uv.lock ./runtimes/marker/
RUN uv sync --project runtimes/marker --frozen
COPY runtimes/docling/pyproject.toml runtimes/docling/uv.lock ./runtimes/docling/
RUN uv sync --project runtimes/docling --frozen
COPY --from=source / /app/
RUN uv pip install --python .venv/bin/python --no-deps .
