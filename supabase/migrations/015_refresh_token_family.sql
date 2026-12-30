-- SEC-019: link the refresh tokens of one login (#160).
--
-- Every token of a login starts with the login's first token (see
-- mcp/oauth.py), so a reused one leads to the row of the live one. The upsert
-- works the family out itself: its signature is unchanged, so a server from
-- before or after this change works on either side of this migration.

alter table oauth_refresh_tokens add column family_id text;
comment on column oauth_refresh_tokens.family_id is
    'SHA-256 (lowercase hex) of the first token of the login. Null on rows saved before 015. The server then uses the row''s own token, so if the new server had already refreshed that login, reuse of its earlier tokens goes undetected after a restart until its next refresh.';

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
    -- Must split tokens as login_root() in mcp/oauth_rules.py does.
    insert into oauth_refresh_tokens
        (token, user_id, email, client_id, scope, expires_at, access_token_issued_at, family_id)
    values
        (p_token, p_user_id::uuid, p_email, p_client_id, p_scope, p_expires_at, p_access_token_issued_at,
         credential_hash(split_part(p_token, '~', 1)))
    on conflict (token) do update set
        user_id                  = excluded.user_id,
        email                    = excluded.email,
        client_id                = excluded.client_id,
        scope                    = excluded.scope,
        expires_at               = excluded.expires_at,
        access_token_issued_at   = excluded.access_token_issued_at,
        family_id                = excluded.family_id;
$$;

-- p_token_hash is the live token's hash: its row has no family if saved before 015.
create function revoke_oauth_refresh_token_family(p_family_id text, p_token_hash text)
returns void
language sql
volatile
security definer
set search_path = public
as $$
    delete from oauth_refresh_tokens where family_id = p_family_id or token = p_token_hash;
$$;
revoke execute on function public.revoke_oauth_refresh_token_family(text, text) from public, anon, authenticated;
grant execute on function public.revoke_oauth_refresh_token_family(text, text) to service_role;
