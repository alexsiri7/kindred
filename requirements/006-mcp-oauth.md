---
id: "006"
title: "MCP OAuth 2.1 authentication"
status: "done"
github_issue: 120
updated: "2026-12-22"
---

## Why

MCP clients (Claude Desktop, Cursor, Windsurf) need a standard way to obtain delegated access to a user's journal without handling credentials directly. OAuth 2.1 with PKCE is the MCP spec's required auth mechanism, and without it no compliant client can connect.

## What

Six HTTP endpoints in `mcp/oauth.py` implementing OAuth 2.1: RFC 9728 protected-resource metadata (`GET /.well-known/oauth-protected-resource`), RFC 8414 authorization-server metadata (`GET /.well-known/oauth-authorization-server`), RFC 7591 dynamic client registration (`POST /oauth/register`, in-memory registry), authorization endpoint (`GET /oauth/authorize`, PKCE S256 only, redirects to web relay `/mcp-auth`), code-from-session exchange (`POST /oauth/code-from-session`, validates Supabase token, issues Kindred auth code), and token endpoint (`POST /oauth/token`, issues HS256 JWT with 7-day expiry and rotating refresh token with 30-day TTL). Auth codes and sessions expire after 10 minutes. All in-memory state is held in `mcp/oauth_state.py`.

Unauthenticated callers cannot exhaust that state (#149). `/oauth/register` is limited to 10 and `/oauth/authorize` to 30 requests per minute per source address; more returns 429 with `Retry-After`. Each store holds at most 10,000 entries. When the client registry is full, the oldest client with no auth code or refresh token is evicted, and the persisted table is pruned separately (oldest without an unexpired refresh token). Each login saves its client again, so a client with a live refresh token survives a restart even if it had been pruned. When sessions are full, the oldest session is evicted. If nothing can be evicted, the endpoint returns 503 with `Retry-After`.

Using a refresh token that was already rotated revokes the live refresh token of that login, so the client must log in again; there is no grace window. Other logins are unaffected, and access tokens already issued stay valid until they expire. Reuse is detected however many refreshes ago the token was used, and whether or not `SECRET_KEY` has changed since. There are two exceptions, both from when token families were added (migration 015). Tokens rotated by the server version before it had successors derived from `SECRET_KEY`, so reuse of one is detected only while the key is unchanged; they expire within 30 days of that deployment. And if the new server refreshes a login before the migration has run, the stored token has no family, so after a server restart reuse of that login's earlier tokens is not detected until the login's next refresh after the migration. If the database delete for a revocation fails, the revocation is held in memory only and the revoked token works again after a restart. A refresh returns 503 and issues nothing when the used token cannot be deleted from the database; the client can retry with the same token, but if the delete had in fact committed, the retry is refused and the client must log in again. Changing `SECRET_KEY` keeps live refresh tokens working; before changing the key for any reason, follow "Replacing SECRET_KEY" in `docs/runbook-railway.md`.

Access tokens carry `iss` (`MCP_BASE_URL`), `aud` (`mcp`), `sub`, `iat` and `exp`, and never the user's email. Validation requires all of them except `iat`; tokens issued before `iss` and `aud` existed are accepted until 2027-01-31. `SECRET_KEY` must be at least 32 bytes and differ from `SUPABASE_JWT_SECRET`, or the server refuses to start; when it is unset, the OAuth endpoints that need it return 501 and connector tokens keep working.
