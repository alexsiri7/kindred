-- Account deletion removes the user's OAuth grants (SEC-007, #148).
--
-- 004 created oauth_refresh_tokens.user_id as plain text with no FK, so
-- delete_my_account() left a deleted user's refresh tokens (and email) behind,
-- still redeemable for new access tokens. Give the column the uuid +
-- on-delete-cascade FK every user-owned table in 001 has.

-- A row whose user is already gone (or whose user_id is not a user id) belongs
-- to no account and would block the FK.
delete from oauth_refresh_tokens t
where not exists (select 1 from auth.users u where u.id::text = t.user_id);

alter table oauth_refresh_tokens
    alter column user_id type uuid using user_id::uuid,
    add constraint oauth_refresh_tokens_user_id_fkey
        foreign key (user_id) references auth.users(id) on delete cascade;

-- p_user_id stays text so the RPC signature (and its grants) are unchanged;
-- text does not implicitly assign to uuid.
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
    insert into oauth_refresh_tokens
        (token, user_id, email, client_id, scope, expires_at, access_token_issued_at)
    values
        (p_token, p_user_id::uuid, p_email, p_client_id, p_scope, p_expires_at, p_access_token_issued_at)
    on conflict (token) do update set
        user_id                  = excluded.user_id,
        email                    = excluded.email,
        client_id                = excluded.client_id,
        scope                    = excluded.scope,
        expires_at               = excluded.expires_at,
        access_token_issued_at   = excluded.access_token_issued_at;
$$;

-- The server loads refresh tokens once, at startup: purge the expired ones there.
create or replace function load_oauth_refresh_tokens()
returns setof oauth_refresh_tokens
language sql
volatile
security definer
set search_path = public
as $$
    delete from oauth_refresh_tokens where expires_at <= now();
    select * from oauth_refresh_tokens;
$$;

-- Report whether the token was still persisted. The server holds refresh
-- tokens in memory, so a row removed by the account-deletion cascade is how it
-- learns the grant was revoked.
drop function delete_oauth_refresh_token(text);
create function delete_oauth_refresh_token(p_token text)
returns boolean
language sql
volatile
security definer
set search_path = public
as $$
    with deleted as (
        delete from oauth_refresh_tokens where token = p_token returning 1
    )
    select exists (select 1 from deleted);
$$;
revoke execute on function public.delete_oauth_refresh_token(text) from public, anon, authenticated;
grant execute on function public.delete_oauth_refresh_token(text) to service_role;
