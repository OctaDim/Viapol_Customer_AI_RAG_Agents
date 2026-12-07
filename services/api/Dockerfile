FROM ghcr.io/astral-sh/uv:0.9.9 AS uv
FROM postgres:16-bookworm AS pgtools
FROM python:3.12-bookworm

COPY --from=uv /uv /usr/local/bin/uv
COPY --from=pgtools /usr/lib/postgresql/16/bin/pg_dump /usr/local/bin/
COPY --from=pgtools /usr/lib/postgresql/16/bin/pg_restore /usr/local/bin/
ENV UV_PYTHON_DOWNLOADS=never PYTHONDONTWRITEBYTECODE=1 VIAPOL_BUNDLED_PYTHON=/opt/viapol/.venv/bin/python VIAPOL_API_BIND=0.0.0.0
WORKDIR /opt/viapol
COPY pyproject.toml uv.lock ./
COPY backup/pyproject.toml backup/uv.lock backup/
RUN uv sync --locked --extra nlp --no-cache && uv sync --locked --project backup --no-cache
COPY viapol/ viapol/
COPY migrations/ migrations/
COPY admin/ admin/
COPY config/defaults/ config/defaults/
COPY backup/archive.py backup/backup.toml backup/
COPY run ./
CMD ["./run"]
