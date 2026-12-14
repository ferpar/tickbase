FROM python:3.12-slim

WORKDIR /app

# curl for the compose healthcheck. psycopg ships binary wheels, so no
# compiler or libpq-dev is needed.
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.26 /uv /bin/uv

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml ./
COPY src/tickbase/__init__.py src/tickbase/__init__.py
RUN uv pip install --system .

COPY . .
RUN uv pip install --system --no-deps -e .

EXPOSE 8000

# glibc creates up to 8 × CPU-count malloc arenas; a long-running pandas +
# yfinance process ratchets its footprint up to its high-water mark and keeps
# it. Capping arenas keeps the resident set small and stable on a 2 GB host.
ENV MALLOC_ARENA_MAX=2

# Each uvicorn worker is a full copy of the process (pandas + yfinance, a few
# hundred MB) with its own Quote cache. Keep 1 on a 2 GB host.
ENV WEB_CONCURRENCY=1

ENV PYTHONUNBUFFERED=1

# The api image applies migrations (Tickbase's and procrastinate's) before it
# starts. The worker runs the same image with a different command (see
# docker-compose.yml).
CMD ["sh", "-c", "alembic upgrade heads && uvicorn tickbase.main:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY}"]
