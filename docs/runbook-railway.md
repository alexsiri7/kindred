# Railway deploy runbook

Two services deploy from this repo via Railway's GitHub integration.
Both build at the repo-root build context so they can `COPY` the
shared `lib/` package.

## Service: mcp

- **Root Directory**: `/`
- **Config-as-code Path**: `railway.toml` (default)
- **Dockerfile**: `mcp/Dockerfile`
- **Required runtime vars** (set in Railway → Variables):
  - `SUPABASE_URL`
  - `SUPABASE_ANON_KEY`
  - `SUPABASE_SERVICE_ROLE_KEY` — used for server-internal OAuth token tables (issue #125)
  - `SUPABASE_JWT_SECRET`
  - `SECRET_KEY` — at least 32 bytes and different from `SUPABASE_JWT_SECRET`;
    the service refuses to start otherwise
  - `MCP_BASE_URL`
  - `MCP_ALLOWED_HOSTS` — comma-separated public hostnames, without scheme,
    that clients use to reach the service, including any custom domain. The
    server refuses to start on Railway without it, and `/mcp` requests to a
    host not listed get a 421.

## Service: web

- **Root Directory**: `/`
- **Config-as-code Path**: `web/railway.toml`
- **Dockerfile**: `web/Dockerfile`
- **Required build args** (set in Railway → Variables → Build):
  - `VITE_SUPABASE_URL`
  - `VITE_SUPABASE_ANON_KEY`
  - `VITE_API_BASE_URL`
  - `VITE_SENTRY_DSN`

## Why both services use repo-root build context

Both services copy the shared `lib/` package into the image and
install their dependencies from the root `uv.lock`. That install
needs the root `pyproject.toml` and the `pyproject.toml` of every
workspace member (`lib/`, `mcp/`, `web/backend/`), so the build
context must include all of them. The web service
also copies `web/frontend/...` and `web/backend/...`, and the MCP
service copies `mcp/...` and `prompts/...` — all of which assume
build context = repo root.

Leaving the web service's **Config-as-code Path** blank causes
Railway to pick up the root-level `railway.toml` (which is the
MCP service config) and deploy `mcp/Dockerfile` to the web URL.
Always set it explicitly to `web/railway.toml`.

## When changing service layout

If you move, rename, or split a service directory, **also update**:

1. The service's `dockerfilePath` in its `railway.toml`.
2. The Railway dashboard `Config-as-code Path` if the toml file moved.
3. Any `COPY <path>` lines in the Dockerfile, and the allowlist in
   `.dockerignore`: a path missing there never reaches the build.
4. Any service-specific `Root Directory` in the Railway dashboard.
5. The Service tables in this runbook (`docs/runbook-railway.md`).
6. The web service's `Required build args` list (here and the `ARG`
   lines in `web/Dockerfile`) if a `VITE_*` variable is added or removed.
7. The Content-Security-Policy in `web/frontend/csp.ts` if the frontend
   starts loading from or connecting to a new external origin. The policy
   applies only to the built app, so `npm run dev` will not show a missing
   origin. `VITE_API_BASE_URL`, `VITE_MCP_BASE_URL`, `VITE_SUPABASE_URL` and
   `VITE_SENTRY_DSN` must each be a full http(s) URL, empty, or start with
   `/`; the build fails otherwise.
8. `[tool.uv.workspace] members` in the root `pyproject.toml` and the
   `COPY <member>/pyproject.toml` lines in both Dockerfiles, if a Python
   directory moved. Then run `uv lock` and commit `uv.lock`.

CI builds both Dockerfiles at repo-root context (the `docker-build`
job in `.github/workflows/ci.yml`), so build-context mismatches in
the Dockerfiles themselves now fail at PR time. The same job fails if
either image runs as root or does not answer `/healthz`. The Railway
dashboard's `Root Directory` and `Config-as-code Path` are still
implicit and not exercised by CI — drift in those settings will
still only fail at the next prod deploy.

## CI-driven deploy (recommended)

`.github/workflows/deploy.yml` runs `railway up` from the repo root after every
CI pass on `main`. Because `railway up` uploads files directly rather than
triggering Railway's GitHub integration, the dashboard **Root Directory** setting
is irrelevant — Railway always receives the full repo context including `lib/`.

### One-time operator setup

1. **Railway dashboard → both services → Settings → Source**:
   - Disable **Deploy on push** (Railway's GitHub auto-deploy) first, before
     adding `RAILWAY_TOKEN`, to prevent a brief window where both Railway
     auto-deploy and CI-deploy fire simultaneously on the next push.

2. **GitHub secret**: `RAILWAY_TOKEN` — generate a project-scoped token in
   Railway → (your project) → Settings → Tokens (not Account → Tokens, to
   limit blast radius to this project), then add it in GitHub Settings →
   Secrets and variables → Actions. Until the secret is set, the Deploy
   workflow **skips silently on every `main` push** — CI stays green but
   no code is deployed to Railway.

   > **Complete this step to enable production deployments.** Every push to
   > `main` is silently skipping the Railway deploy until `RAILWAY_TOKEN` is
   > present. Nothing is broken, but nothing is shipping.

3. **Railway dashboard → `web` service → Settings → Source**:
   - Set **Config-as-code Path**: `web/railway.toml`
     (so `railway up --service web` picks `web/Dockerfile`, not the root MCP config)

`VITE_*` build variables stay in Railway — no changes needed there.

### After setup

Every merge to `main` that passes CI triggers one CI-managed deploy per service.
The Root Directory dashboard setting is no longer on the critical path; drift
there cannot break production deploys.

### Rotating RAILWAY_TOKEN

If the token is compromised or expired:

1. Generate a new project-scoped token in Railway → (your project) → Settings → Tokens.
2. Update the GitHub secret: Settings → Secrets and variables → Actions → `RAILWAY_TOKEN` → Update.
3. Revoke the old token in Railway → (your project) → Settings → Tokens.

Deploys will fail with an auth error while the token is invalid; they resume automatically on the next push after the secret is updated.

## Replacing SECRET_KEY

`SECRET_KEY` signs the access tokens the `mcp` service issues. If it leaks,
anyone holding it can forge one, so replace it at once.

1. Until 30 days after the version with migration
   `015_refresh_token_family.sql` is deployed, first run this in the Supabase
   SQL editor, whatever the reason for the change:

   ```sql
   delete from oauth_refresh_tokens;
   ```

   The version before it derived refresh tokens from the key, so a leaked key
   and a used refresh token give the live one, and after a key change reuse of
   those tokens is no longer detected. Everyone has to log in again. After
   those 30 days, skip this step.
2. Set the new `SECRET_KEY` in Railway → `mcp` → Variables and restart `mcp`.
   The restart also drops the refresh tokens that step 1 deleted from the
   server's memory.

All access tokens stop working at the restart. Clients whose refresh tokens
were kept get new ones without logging in.

## Current status

**Pending operator setup**: The `RAILWAY_TOKEN` GitHub Actions secret has **not been set**.
Production deploys are **skipped (with notice in the Actions log)** on every `main` push.
The Deploy workflow marks each GitHub Deployment as `inactive` (skipped) or `success`
(deployed) so the pipeline health monitor does not raise false alerts.

No code is being deployed to Railway until the one-time operator setup
(§ One-time operator setup) is completed.

Follow the setup steps above to enable production deployments.

## Diagnosing a failed deploy

If a Railway deploy fails within ~60s of starting, suspect a
build-context mismatch (a `COPY` line referencing a path that
isn't reachable from the configured Root Directory). Check:

```bash
gh api repos/<owner>/<repo>/deployments?per_page=5 \
  | jq '.[] | {id, sha, env: .environment, created_at}'

gh api repos/<owner>/<repo>/deployments/<id>/statuses \
  | jq '.[] | {state, created_at}'
```

A sub-minute `failure` status almost always means the Dockerfile
couldn't `COPY` something it expected. Verify the service's
**Root Directory** and **Config-as-code Path** match the table
above before retrying.

If the `mcp` build succeeds but its healthcheck fails, look in the service
logs for `MCP_ALLOWED_HOSTS is empty`. Set the variable for that environment
and redeploy.

## Diagnosing a failed tool call

When an MCP tool fails and the server does not recognise the failure as the
caller's mistake, the client sees only
`Kindred had an internal error (reference <id>)`. A few rare bad arguments, such
as an unknown time zone (code `22023`), also end up here. To find the cause:

1. Search the `mcp` service's Railway logs for the reference. The
   `tool_failed` line gives the exception type and, for database errors, the
   Postgres or PostgREST code.
2. Look up the same ID in Sentry for the stack trace. Without `SENTRY_DSN`,
   only the log line exists.

Neither place holds the exception's message, because database errors quote the
journal row they rejected.
