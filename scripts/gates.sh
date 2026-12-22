#!/usr/bin/env bash
set -euo pipefail

echo "=== Kindred gates ==="

echo "--- python: install from uv.lock ---"
uv sync --locked --all-packages
export PATH="$PWD/.venv/bin:$PATH"

# Shared lib
if [ -d "lib" ]; then
  echo "--- lib: lint ---"
  cd lib
  ruff check .
  echo "--- lib: typecheck ---"
  mypy .
  echo "--- lib: test ---"
  pytest -q
  cd ..
fi

# MCP server
if [ -d "mcp" ]; then
  echo "--- mcp: lint ---"
  cd mcp
  ruff check .
  echo "--- mcp: typecheck ---"
  mypy .
  echo "--- mcp: test ---"
  pytest -q
  cd ..
fi

# Web app backend
if [ -d "web/backend" ]; then
  echo "--- web/backend: lint ---"
  cd web/backend
  ruff check .
  echo "--- web/backend: typecheck ---"
  mypy .
  echo "--- web/backend: test ---"
  pytest -q
  cd ../..
fi

# Web app frontend
if [ -d "web/frontend" ]; then
  echo "--- web/frontend: lint + typecheck ---"
  cd web/frontend
  npm ci --silent
  npm run lint
  npm run typecheck
  echo "--- web/frontend: test ---"
  npm test -- --run
  cd ../..
fi

echo "--- service-role boundary check (#44) ---"
# Per #44, service_role / service_client must not appear in request-handling
# code (mcp/, web/backend/, lib/). Tests legitimately reference them for
# historical context so are excluded. The single allowed exception is the
# mcp-only OAuth persistence layer (server-side token/client storage) and the
# mcp setting that declares its key.
if grep -rn --include='*.py' --exclude-dir=tests -E 'service_role|service_client' mcp/ web/backend/ lib/ \
    | grep -v -E '^(mcp/settings\.py|mcp/services/oauth_store\.py):'; then
  echo "FAIL: service_role / service_client reference found in request-handling code."
  echo "      Per #44, these are only allowed under scripts/ and supabase/"
  echo "      (plus mcp/services/oauth_store.py and mcp/settings.py)."
  exit 1
fi

echo "=== All gates passed ==="
