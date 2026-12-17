FROM ghcr.io/astral-sh/uv:0.9.9 AS uv
FROM postgres:16-bookworm AS pgtools
FROM python:3.12-bookworm

COPY --from=uv /uv /usr/local/bin/uv
COPY --from=pgtools /usr/lib/postgresql/16/bin/pg_dump /usr/local/bin/
COPY --from=pgtools /usr/lib/postgresql/16/bin/pg_restore /usr/local/bin/
ENV UV_PYTHON_DOWNLOADS=never PYTHONDONTWRITEBYTECODE=1 VIAPOL_BUNDLED_PYTHON=/opt/viapol/.venv/bin/python VIAPOL_API_BIND=0.0.0.0
WORKDIR /opt/viapol
COPY packages/viapol_mcp /packages/viapol_mcp
COPY services/api/pyproject.toml services/api/uv.lock ./
COPY services/api/backup/pyproject.toml services/api/backup/uv.lock backup/
RUN uv sync --locked --extra nlp --no-cache && uv sync --locked --project backup --no-cache
COPY services/api/viapol/ viapol/
COPY services/api/migrations/ migrations/
COPY services/api/admin/ admin/
COPY services/api/config/defaults/ config/defaults/
COPY services/api/backup/archive.py services/api/backup/backup.toml backup/
COPY services/api/run ./
CMD ["./run"]
