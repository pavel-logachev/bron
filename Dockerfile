FROM ghcr.io/astral-sh/uv:0.13.9 AS uv
FROM python:3.12-slim

ARG BRON_REVISION=local
LABEL org.opencontainers.image.revision=$BRON_REVISION
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY bron/ ./bron/
# Запускаем установленный пакет, а не копию исходников из каталога сборки.
RUN uv sync --locked --no-dev --no-editable \
    && rm -rf /app/bron \
    && groupadd --gid 1000 bron \
    && useradd --uid 1000 --gid 1000 --no-create-home bron \
    && install -d -m 0700 -o bron -g bron /app/data
COPY --chmod=755 deploy/entrypoint.sh /usr/local/bin/bron-entrypoint

USER bron
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=3s --start-period=15s --retries=6 \
    CMD ["python", "-c", "import json, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2); p = json.load(r); assert r.status == 200 and p.get('status') == 'ok' and p.get('version')"]
ENTRYPOINT ["bron-entrypoint"]
CMD ["uvicorn", "bron.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
