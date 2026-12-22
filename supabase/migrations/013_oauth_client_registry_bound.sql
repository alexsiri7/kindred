-- Bound the persisted OAuth client registry (SEC-008, #149).
--
-- /oauth/register is unauthenticated and clients never expire, so anyone could
-- grow oauth_registered_clients without limit and, once the server's in-memory
-- registry was full, block every new client, even after a restart.

-- Saving a client also prunes the oldest clients beyond the newest 10000 (mirrors
-- MAX_ENTRIES_PER_DICT in mcp/oauth_state.py). Clients with a live refresh
-- token are never pruned: only a verified user can obtain one, and the token
-- endpoint refuses a grant whose client is gone.
create or replace function upsert_oauth_registered_client(
    p_client_id                  text,
    p_client_secret              text,
    p_redirect_uris              jsonb,
    p_client_name                text,
    p_grant_types                jsonb,
    p_response_types             jsonb,
    p_token_endpoint_auth_method text,
    p_scope                      text
) returns void
language sql
volatile
security definer
set search_path = public
as $$
    insert into oauth_registered_clients
        (client_id, client_secret, redirect_uris, client_name, grant_types,
         response_types, token_endpoint_auth_method, scope)
    values
        (p_client_id, p_client_secret, p_redirect_uris, p_client_name, p_grant_types,
         p_response_types, p_token_endpoint_auth_method, p_scope)
    on conflict (client_id) do update set
        client_secret              = excluded.client_secret,
        redirect_uris              = excluded.redirect_uris,
        client_name                = excluded.client_name,
        grant_types                = excluded.grant_types,
        response_types             = excluded.response_types,
        token_endpoint_auth_method = excluded.token_endpoint_auth_method,
        scope                      = excluded.scope;

    delete from oauth_registered_clients where client_id in (
        select c.client_id
        from oauth_registered_clients c
        where not exists (
            select 1 from oauth_refresh_tokens t
            where t.client_id = c.client_id and t.expires_at > now()
        )
        order by c.created_at desc, c.client_id
        offset 10000
    );
$$;

-- The API's max_rows also caps function results, so the order decides which
-- clients a restart keeps: those with a live refresh token, then the newest.
create or replace function load_oauth_registered_clients()
returns setof oauth_registered_clients
language sql
stable
security definer
set search_path = public
as $$
    select c.*
    from oauth_registered_clients c
    order by
        exists (
            select 1 from oauth_refresh_tokens t
            where t.client_id = c.client_id and t.expires_at > now()
        ) desc,
        c.created_at desc;
$$;
