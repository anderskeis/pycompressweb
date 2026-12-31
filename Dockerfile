# Multi-stage build with digest-pinned Python 3.12 Alpine, patched via
# `apk upgrade --no-cache` so Alpine security fixes land on every rebuild.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b AS builder

# hadolint ignore=DL3018
RUN apk upgrade --no-cache && \
    apk add --no-cache \
      build-base \
      jpeg-dev \
      zlib-dev \
      libwebp-dev \
      lcms2-dev

WORKDIR /build

RUN python -m venv /opt/venv
COPY requirements-pip.txt requirements.txt ./
RUN /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements-pip.txt && \
    /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.txt && \
    /opt/venv/bin/pip uninstall -y pip

FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b

# Patch Alpine runtime packages and remove unused base pip so no pip CVEs ship.
# hadolint ignore=DL3018
RUN apk upgrade --no-cache && \
    apk add --no-cache \
      libjpeg-turbo \
      zlib \
      libwebp \
      lcms2 && \
    python -m pip uninstall -y pip && \
    addgroup -g 1000 -S appuser && \
    adduser -u 1000 -S -G appuser -h /app -s /sbin/nologin appuser && \
    mkdir -p /app /tmp/pycompressweb/uploads /tmp/pycompressweb/output && \
    chown -R 1000:1000 /app /tmp/pycompressweb

LABEL org.opencontainers.image.source="https://github.com/anderskeis/pycompressweb" \
      dk.merloch.app="pycompressweb"

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=1000:1000 app.py run.py ./
COPY --chown=1000:1000 templates/ templates/

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMPDIR="/tmp/pycompressweb"

USER 1000:1000

EXPOSE 5050

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5050/', timeout=4)"]

# Run with gunicorn for production (600s timeout for large batch processing).
CMD ["gunicorn", "--bind", "0.0.0.0:5050", "--workers", "2", "--timeout", "600", "--graceful-timeout", "600", "app:app"]
