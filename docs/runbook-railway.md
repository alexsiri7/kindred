# Railway deploy runbook

Two services deploy from this repo via Railway's GitHub integration.
Both build at the repo-root build context so they can `COPY` the
shared `lib/` package.

The build and deploy settings below live on each Railway service, not in
this repo: Railway stops reading `railway.toml` files on 2027-01-01. Leave
**Config-as-code Path** empty on both services.

## Service: mcp

- **Root Directory**: `/`
- **Dockerfile path**: `mcp/Dockerfile`
- **Healthcheck**: `/healthz`, 30-second timeout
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
- **Dockerfile path**: `web/Dockerfile`
- **Healthcheck**: `/healthz`, 60-second timeout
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

Neither Dockerfile is at the repo root, so Railway cannot find it by
itself. Always set the **Dockerfile path** of each service explicitly.

## When changing service layout

If you move, rename, or split a service directory, **also update**:

1. The service's **Dockerfile path** in the Railway dashboard.
2. The service's **Healthcheck** path there, if the endpoint moved.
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
dashboard's `Root Directory`, `Dockerfile path` and `Healthcheck` are still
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
   workflow **skips on every `main` push** and CI stays green. Once
   **Deploy on push** is off (step 1), nothing deploys until this secret
   is present, so do both steps together.

3. **Railway dashboard → `web` service → Settings → Source**:
   - Check that **Dockerfile path** is `web/Dockerfile`
     (`railway up --service web` builds with the service's own settings)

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

## Database migrations

`.github/workflows/migrate.yml` applies `supabase/migrations/` to staging (when
its secrets are configured), then to production. On a push to `main` it runs as
the `Migrate` job of the CI run, after every other CI job has passed. If any of
them fails, nothing is migrated. Pull requests and dispatched CI runs never
migrate.

`deploy.yml` waits for the whole CI run, so it starts only after the migration
has succeeded. Railway's GitHub integration waits only if **Wait for CI** is on
(Railway dashboard → each service → Settings → Source). While it is off, new
code goes live before its migration, and goes live without it if CI fails.

Missing Supabase secrets skip the migration with a warning and leave the run
green. To confirm that a migration ran, check that the "Apply migrations to
prod" step was not skipped.

The production job names the `production` environment, so GitHub also records a
deployment for each run of it. In the deployments list, those records are
migrations; Railway's own are named `<project> / production`.

### Retrying a migration

- Re-run the failed jobs of the CI run on `main`. `supabase db push` applies
  only the migrations missing from the database.
- Or run the **Migrate** workflow manually on `main`. It is skipped on any other
  branch, and fails unless the commit already has a successful CI run. A failed
  migration fails its CI run, so in that case run CI manually on `main` first.

Neither path deploys the code. What the failure did to the deploy of its commit
depends on how you deploy:

- **Railway, with Wait for CI off**: the deploy did not wait, so the code is
  probably already live without its migration. Retry the migration promptly;
  no deploy is needed afterwards.
- **Railway, with Wait for CI on**: the deploy was held back. Once the migration
  has succeeded, check in Railway that the commit was deployed, and deploy it
  there if it was skipped.
- **CI-driven (`deploy.yml`)**: the deploy was skipped, and `deploy.yml` ignores
  re-runs and manual CI runs. Once the migration has succeeded, start
  `deploy.yml` manually on `main`.

If the push fails with "Remote migration versions not found in local migrations
directory", the database records a migration whose file is not in that commit.
Do not run the `supabase migration repair` command the CLI suggests: it would
mark an applied migration as not applied. What to do depends on the commit:

- **Older than the latest `main`**: usually a newer commit has already migrated
  the database, including this commit's files. Do not retry the older run. To
  confirm that the schema is current, run **Migrate** on `main`.
- **The latest `main`** (or that **Migrate** run fails the same way): an applied
  migration file was removed or renamed, for example by a revert, or a migration
  was applied from outside `main`. Put the file back on `main` under its original
  name. To undo what it did, add a new migration.

### Restricting the production credentials

A manual run uses the workflow file of the selected branch, so anyone who can
push a branch can remove the checks above and run it. Only repository settings
can close that. In GitHub Settings → Environments → `production` (create it if it
is missing; `kindred / production` is Railway's and is not used here):

1. Restrict deployment branches to `main`.
2. Add `SUPABASE_ACCESS_TOKEN` as an environment secret. Keep the value at hand
   until step 3 is confirmed; GitHub does not show it again.
3. Delete the repository-level copy, then run **Migrate** on `main` and confirm
   that "Apply migrations to prod" was not skipped. Checking before the deletion
   is not enough: a missing or misnamed environment secret falls back to the
   repository copy. If the step was skipped, correct the environment secret, or
   restore the repository copy until you can.
   From then on, rotate this secret only in the environment. A repository copy
   would not be used by production, and would reopen the bypass above.
   Staging also reads `SUPABASE_ACCESS_TOKEN`, so it needs its own environment
   before it can be configured.
4. Optional: add required reviewers. Every push to `main` then waits for
   approval, with or without a new migration, and so do deploys that wait for CI.

## Current status

**Pending operator setup**: The `RAILWAY_TOKEN` GitHub Actions secret has **not been set**.
Production deploys are **skipped (with notice in the Actions log)** on every `main` push.
The Deploy workflow marks each GitHub Deployment as `inactive` (skipped) or `success`
(deployed) so the pipeline health monitor does not raise false alerts.

Production is deployed by Railway's GitHub integration instead, on every push
to `main`. Unless **Wait for CI** is on, it does not wait for CI or for
database migrations (§ Database migrations).

Follow § One-time operator setup to switch to CI-driven deploys.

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
**Root Directory** and **Dockerfile path** match the table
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
