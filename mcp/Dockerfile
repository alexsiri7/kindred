# Build with: docker build -f mcp/Dockerfile -t kindred-mcp .
# (Build context must be the repo root so we can copy ../prompts and ../lib.)
FROM python:3.12-slim

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

# Install exactly what uv.lock pins, checking hashes. --locked fails the build
# if any workspace pyproject.toml has drifted from the lock.
COPY pyproject.toml uv.lock /src/
COPY lib/pyproject.toml /src/lib/
COPY mcp/pyproject.toml /src/mcp/
COPY web/backend/pyproject.toml /src/web/backend/
RUN cd /src && UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --no-cache --package kindred-mcp
ENV PATH="/src/.venv/bin:$PATH"

# The shared lib is imported from source as `lib.*` via PYTHONPATH.
COPY lib/ /app/lib/

COPY mcp/ /app/
COPY prompts/ /prompts/

ENV PYTHONPATH=/app
EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
