-- SEC-030: change pattern counts and account settings in one statement (#170).
--
-- Both used to be computed in the app from an older copy and written back, which
-- lost concurrent increments and reverted settings changed since the copy was
-- made. A single UPDATE works on the stored row, under its row lock.

-- Security invoker, so the policies on patterns still decide whose row it is.
create function record_pattern_seen(p_pattern_id uuid)
returns void
language sql
volatile
security invoker
set search_path = public
as $$
    update patterns
       set occurrence_count = occurrence_count + 1,
           last_seen_at = now()
     where id = p_pattern_id
       and user_id = auth.uid();
$$;
revoke all on function record_pattern_seen(uuid) from public, anon;
grant execute on function record_pattern_seen(uuid) to authenticated;

-- The settings live in auth.users.raw_user_meta_data, which the authenticated
-- role can't write directly. The auth server's own metadata update (PUT
-- /auth/v1/user) reads the row without a lock and writes the whole column, so
-- overlapping changes would still be lost there. This security-definer function
-- writes three typed keys of the caller's own row; null means "not supplied".
create function update_my_settings(
    p_timezone                          text default null,
    p_transcript_enabled                boolean default null,
    p_crisis_disclaimer_acknowledged_at text default null
)
returns jsonb
language sql
volatile
security definer
set search_path = public, auth
as $$
    update auth.users
       set raw_user_meta_data = coalesce(raw_user_meta_data, '{}'::jsonb)
               || jsonb_strip_nulls(jsonb_build_object(
                      'timezone', p_timezone,
                      'transcript_enabled', p_transcript_enabled,
                      'crisis_disclaimer_acknowledged_at', p_crisis_disclaimer_acknowledged_at
                  )),
           updated_at = now()
     where id = auth.uid()
    returning raw_user_meta_data;
$$;
revoke all on function update_my_settings(text, boolean, text) from public, anon;
grant execute on function update_my_settings(text, boolean, text) to authenticated;
