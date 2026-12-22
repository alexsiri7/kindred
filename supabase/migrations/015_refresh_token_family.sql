-- SEC-019: link the refresh tokens of one login (#160).
--
-- Every token of a login starts with the login's first token (see
-- mcp/oauth.py), so a reused one leads to the row of the live one. The upsert
-- works the family out itself: its signature is unchanged, so a server from
-- before or after this change works on either side of this migration.

alter table oauth_refresh_tokens add column family_id text;
comment on column oauth_refresh_tokens.family_id is
    'SHA-256 (lowercase hex) of the first token of the login. Null, on rows from before 015, means the row''s own token.';

create or replace function upsert_oauth_refresh_token(
    p_token                  text,
    p_user_id                text,
    p_email                  text,
    p_client_id              text,
    p_scope                  text,
    p_expires_at             timestamptz,
    p_access_token_issued_at timestamptz
) returns void
language sql
volatile
security definer
set search_path = public
as $$
    -- The pattern must match _login_root() in mcp/oauth.py.
    insert into oauth_refresh_tokens
        (token, user_id, email, client_id, scope, expires_at, access_token_issued_at, family_id)
    values
        (p_token, p_user_id::uuid, p_email, p_client_id, p_scope, p_expires_at, p_access_token_issued_at,
         credential_hash(substring(p_token from '^(?:[0-9]{1,4}\.)?[^.]+')))
    on conflict (token) do update set
        user_id                  = excluded.user_id,
        email                    = excluded.email,
        client_id                = excluded.client_id,
        scope                    = excluded.scope,
        expires_at               = excluded.expires_at,
        access_token_issued_at   = excluded.access_token_issued_at,
        family_id                = excluded.family_id;
$$;

create function revoke_oauth_refresh_token_family(p_family_id text)
returns void
language sql
volatile
security definer
set search_path = public
as $$
    delete from oauth_refresh_tokens where coalesce(family_id, token) = p_family_id;
$$;
revoke execute on function public.revoke_oauth_refresh_token_family(text) from public, anon, authenticated;
grant execute on function public.revoke_oauth_refresh_token_family(text) to service_role;
