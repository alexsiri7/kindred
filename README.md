# Kindred

AI reflective journaling via MCP. Your AI assistant is the conversation; Kindred is the memory and structure. Works with any MCP-capable client (Claude Projects, ChatGPT, Gemini Gems, and others).

See [docs/kindred-prd-dd.md](docs/kindred-prd-dd.md) for the full PRD and design doc.

## Structure

```
lib/           # Shared Python package: db helpers, embeddings, services
mcp/           # MCP server (FastAPI, Python 3.12)
web/
  backend/     # Web app API (FastAPI, Python 3.12)
  frontend/    # React 19 + TypeScript + Vite + Tailwind + Zustand
prompts/       # kindred-guide.md — behavioural guide served as the kindred://guide MCP resource
supabase/
  migrations/  # SQL migrations
scripts/
  gates.sh     # CI: lint + typecheck + test
pyproject.toml # uv workspace: lib, mcp, web/backend + Python dev tools
uv.lock        # Pinned, hashed versions of every Python dependency
```

## Quickstart

Python dependencies are installed with [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
cp .env.example .env                                 # fill in Supabase + Requesty keys
supabase db push                                     # apply migrations to your project

# Install the Python dependencies pinned in uv.lock
uv sync --all-packages

# MCP server (port 8000)
cd mcp && PYTHONPATH=.. uv run --no-sync uvicorn main:app --host 0.0.0.0 --port 8000

# Web backend (port 8001)
cd web/backend && PYTHONPATH=../.. uv run --no-sync uvicorn main:app --host 0.0.0.0 --port 8001

# Web frontend (Vite dev server, port 5173)
cd web/frontend && npm install && npm run dev
```

## Setup

See [docs/setup.md](docs/setup.md) for client-specific setup (Claude Projects, ChatGPT, Gemini Gems).

## Deployment

Both services run on Railway. Today Railway's GitHub integration deploys every push to `main`, without waiting for CI or for database migrations unless **Wait for CI** is on (see [Current status](docs/runbook-railway.md#current-status)). Once `RAILWAY_TOKEN` is set, every merge to `main` that passes all CI checks is deployed by `.github/workflows/deploy.yml`, which runs `railway up` from the repo root. Deploying from the repo root means the Railway dashboard **Root Directory** setting is irrelevant — `lib/` is always reachable.

Database migrations in `supabase/migrations/` are applied to production by the last job of the CI run on `main`, only after every other CI job has passed. See [Database migrations](docs/runbook-railway.md#database-migrations) for retries and manual runs.

Before changing any `Dockerfile`, `railway.toml`, or the `lib/` layout, see [docs/runbook-railway.md](docs/runbook-railway.md) for the per-service Railway dashboard contract and CI-driven deploy setup steps.

CI also runs a `docker-build` gate that builds both `mcp/Dockerfile` and `web/Dockerfile` at repo-root context on every PR, then checks that each image starts as a non-root user and answers `/healthz`, catching build-context mismatches and broken or root images before they reach prod.

## Development

```bash
./scripts/gates.sh   # run lint + typecheck + test across all three trees
```

### Dependencies

To add or change a Python dependency, edit the `pyproject.toml` of the package that uses it (dev tools go in the root one), run `uv lock`, and commit both files. CI and the image builds fail if they disagree. Only packages that publish wheels can be installed.

`.github/workflows/dependency-audit.yml` checks the locked runtime dependencies, Python and npm, for known vulnerabilities: on pull requests that change dependencies, on every push to `main`, and daily. It is separate from the CI workflow, so a new advisory does not block deploys. Dependabot opens weekly update pull requests.

## GitHub Actions secrets

Three secrets must be added in the repo's **Settings → Secrets and variables → Actions**. The two Supabase secrets belong in the `production` environment instead once you have [restricted the production credentials](docs/runbook-railway.md#restricting-the-production-credentials); after that, do not add them here again.

| Secret | Workflow | Description |
|---|---|---|
| `SUPABASE_ACCESS_TOKEN` | migrate.yml | Supabase personal access token (create at https://supabase.com/dashboard/account/tokens) |
| `SUPABASE_DB_PASSWORD` | migrate.yml | Production database password for your Supabase project |
| `RAILWAY_TOKEN` | deploy.yml | Railway API token — generate in Railway → (your project) → Settings → Tokens. Without this secret, the deploy workflow skips with a notice in the Actions log and marks each GitHub Deployment as `inactive` so the pipeline health monitor does not raise false alerts. |
