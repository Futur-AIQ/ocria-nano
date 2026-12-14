# syntax=docker/dockerfile:1
# One file, two images: `api` and `worker`. They run the same code with different commands.
# `worker-test` is the worker image with the OCR tests, which need LibreOffice and the model.

FROM python:3.12.16-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups

FROM build AS build-worker
RUN uv sync --locked --no-default-groups --group worker

# The weights have their own licence, which is stored next to them: see plan.md, section 2.
# Build with OCR_MODEL=none to leave them out and use the Tesseract backend.
FROM build-worker AS model
ARG OCR_MODEL=ocria-nano
ENV LITEPARSE_MODEL_DIR=/opt/liteparse/models
RUN mkdir -p "$LITEPARSE_MODEL_DIR" \
    && if [ "$OCR_MODEL" != none ]; then /opt/venv/bin/lit models pull "$OCR_MODEL"; fi

FROM python:3.12.16-slim-trixie AS runtime
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# The base image can be older than Debian's latest security updates.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin ocr
COPY --from=build /opt/venv /opt/venv
WORKDIR /srv
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
USER ocr

FROM runtime AS worker
USER root
# Debian removes old package versions, so these follow its security updates instead of being pinned.
# Liberation, Carlito and Caladea have the same letter widths as the common Microsoft fonts, which
# keeps page layouts. Noto and WenQuanYi cover other scripts: text without a font would be lost.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui \
        fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea \
        fonts-dejavu-core fonts-noto-core fonts-wqy-microhei \
        tesseract-ocr-eng tini \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o ocr -g ocr -m 0700 /var/lib/ocr-work
COPY --from=build-worker /opt/venv /opt/venv
COPY --from=model /opt/liteparse/models /opt/liteparse/models
ENV TMPDIR=/var/lib/ocr-work HOME=/var/lib/ocr-work \
    LITEPARSE_MODEL_DIR=/opt/liteparse/models \
    TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata
USER ocr
# tini reaps any process that a killed conversion leaves behind.
ENTRYPOINT ["tini", "--"]
# exec form, so Celery receives SIGTERM and finishes its current job before it stops.
CMD ["celery", "-A", "app.worker.celery_app", "--quiet", "worker", "--without-gossip", "--without-mingle"]

FROM build-worker AS build-test
RUN uv sync --locked --no-default-groups --group worker --group dev

FROM worker AS worker-test
COPY --from=build-test /opt/venv /opt/venv
COPY pyproject.toml ./
COPY tests ./tests
ENV OCR_TESTS_REQUIRED=1
CMD ["pytest", "-p", "no:cacheprovider", "tests/ocr"]

FROM runtime AS api
USER root
RUN install -d -o ocr -g ocr -m 0700 /var/lib/ocr-uploads
USER ocr
ENV TMPDIR=/var/lib/ocr-uploads
EXPOSE 8000
CMD ["uvicorn", "--factory", "app.main:create_app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "30"]
