FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 appuser

WORKDIR /app

COPY pyproject.toml README.md alembic.ini ./
COPY app ./app
COPY alembic ./alembic
COPY entrypoint.sh /entrypoint.sh

RUN set -eu; \
    ok=0; \
    for attempt in 1 2 3 4 5; do \
      if pip install --no-cache-dir --timeout 180 --retries 10 setuptools wheel \
        && pip install --no-cache-dir --no-build-isolation --timeout 180 --retries 10 .; then \
        ok=1; \
        break; \
      fi; \
      echo "pip install failed on attempt ${attempt}"; \
      sleep 8; \
    done; \
    test "$ok" = 1; \
    chmod 755 /entrypoint.sh; \
    mkdir -p /data/documents; \
    chown -R appuser:appuser /app /data

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=10 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health')"

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
