FROM ghcr.io/astral-sh/uv:0.9.9 AS uv
FROM python:3.12-bookworm

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never PYTHONDONTWRITEBYTECODE=1 VIAPOL_BUNDLED_PYTHON=/opt/viapol/.venv/bin/python
WORKDIR /opt/viapol
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-cache
COPY viapol_public_bot/ viapol_public_bot/
COPY config/bootstrap.toml config/
COPY main.py run ./
CMD ["./run"]
