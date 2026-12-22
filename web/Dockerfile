# Build with: docker build -f web/Dockerfile -t kindred-web .
# (Build context must be the repo root so COPY lib/ can reach ../lib.)

# Stage 1: build the React frontend
FROM node:20-slim AS frontend-build
WORKDIR /build

ARG VITE_SUPABASE_URL
ARG VITE_SUPABASE_ANON_KEY
ARG VITE_API_BASE_URL
ARG VITE_SENTRY_DSN

ENV VITE_SUPABASE_URL=$VITE_SUPABASE_URL
ENV VITE_SUPABASE_ANON_KEY=$VITE_SUPABASE_ANON_KEY
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
ENV VITE_SENTRY_DSN=$VITE_SENTRY_DSN

COPY web/frontend/package*.json ./
RUN npm ci --silent
COPY web/frontend/ ./
RUN npm run build

# Stage 2: Python backend + built frontend assets
FROM python:3.12-slim
WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

# Install exactly what uv.lock pins, checking hashes. --locked fails the build
# if any workspace pyproject.toml has drifted from the lock.
COPY pyproject.toml uv.lock /src/
COPY lib/pyproject.toml /src/lib/
COPY mcp/pyproject.toml /src/mcp/
COPY web/backend/pyproject.toml /src/web/backend/
RUN cd /src && UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --no-cache --package kindred-web-backend
ENV PATH="/src/.venv/bin:$PATH"

# The shared lib is imported from source as `lib.*` via PYTHONPATH.
COPY lib/ /app/lib/

COPY web/backend/ /app/
COPY --from=frontend-build /build/dist /app/static

ENV PYTHONPATH=/app
EXPOSE 8001
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
