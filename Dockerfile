FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

COPY pyproject.toml README.md alembic.ini ./
COPY app ./app

RUN python -m pip wheel --wheel-dir=/wheels .

FROM python:3.12-slim AS runtime

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --system --gid 10001 ledger \
    && useradd --system --uid 10001 --gid ledger --home-dir /nonexistent \
        --shell /usr/sbin/nologin ledger \
    && python -m venv /opt/venv

COPY --from=builder /wheels /wheels
RUN pip install --no-index --find-links=/wheels double-entry-ledger==0.1.0 \
    && rm -rf /wheels

# Alembic resolves script_location relative to the working directory. Keep its configuration and
# migration scripts in the runtime image while the importable application ships as a wheel.
COPY --from=builder /build/alembic.ini ./alembic.ini
COPY --from=builder --chown=ledger:ledger /build/app/db/migrations ./app/db/migrations

USER 10001:10001

EXPOSE 8000
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "15"]
