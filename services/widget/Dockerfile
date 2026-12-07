FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/viapol
COPY main.py run ./
COPY static/ static/
COPY config/defaults.toml config/
CMD ["./run"]
