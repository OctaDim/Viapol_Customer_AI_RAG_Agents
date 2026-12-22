FROM ghcr.io/astral-sh/uv:0.9.9 AS uv
FROM python:3.12-bookworm

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never PYTHONDONTWRITEBYTECODE=1 VIAPOL_BUNDLED_PYTHON=/opt/viapol/.venv/bin/python
WORKDIR /opt/viapol
COPY packages/viapol_mcp /packages/viapol_mcp
COPY services/mcp_sources/pyproject.toml services/mcp_sources/uv.lock ./
RUN uv sync --locked --no-cache
COPY services/mcp_sources/server.py services/mcp_sources/run ./
CMD ["./run"]
