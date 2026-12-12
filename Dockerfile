# Shipmas web app: the public page, the Linq webhook and iMessage assistant, the video pipeline, /api/*.
# Secrets come from the host's secret store as environment variables; .env is never copied in.
FROM python:3.12-slim

# ffmpeg assembles the videos; DejaVu/Liberation draw captions and covers (DejaVu covers Cyrillic, Kyrgyz included).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core fonts-liberation sqlite3 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    MIDDLEMAN_HOME=/app

WORKDIR /app

# Dependencies first (cached between deploys), then the app itself.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra luxor --no-install-project
COPY src ./src
COPY config ./config
RUN uv sync --frozen --no-dev --extra luxor

# /app/data is the persistent volume (SQLite lives there).
EXPOSE 8080
CMD ["/app/.venv/bin/middleman", "web", "--host", "0.0.0.0", "--port", "8080"]
