-- SEC-021: let the data export list the OAuth grants of auth.uid() (#162).
--
-- oauth_refresh_tokens has no user policy on purpose (see 004): an owner-select
-- policy would let any user session read the token hashes. This
-- security-definer function is the only way in: it lists the caller's own
-- grants, with the name of the client each was given to, and no token value.
-- It returns one jsonb value because PostgREST's max-rows would silently cut a
-- set of rows.

create function my_oauth_grants()
returns jsonb
language sql
stable
security definer
set search_path = public
as $$
    select coalesce(
        jsonb_agg(
            jsonb_build_object(
                'client_id', t.client_id,
                'client_name', c.client_name,
                'email', t.email,
                'scope', t.scope,
                'created_at', t.created_at,
                'access_token_issued_at', t.access_token_issued_at,
                'expires_at', t.expires_at
            )
            order by t.created_at
        ),
        '[]'::jsonb
    )
    from oauth_refresh_tokens t
    left join oauth_registered_clients c using (client_id)
    where t.user_id = auth.uid();
$$;
revoke all on function my_oauth_grants() from public, anon;
grant execute on function my_oauth_grants() to authenticated;
