-- SEC-005: let app code check the "Save transcripts" setting for auth.uid().
--
-- The setting lives in auth.users.raw_user_meta_data (written by the
-- self-service PUT /auth/v1/user), which the authenticated role can't read
-- directly. This narrowly-scoped security-definer function is the only way
-- in: it reads one boolean for the caller's own row, nothing else.

create or replace function my_transcript_enabled()
returns boolean
language sql
stable
security definer
set search_path = public, auth
as $$
    select coalesce((raw_user_meta_data ->> 'transcript_enabled')::boolean, true)
      from auth.users
     where id = auth.uid();
$$;
revoke all on function my_transcript_enabled() from public;
grant execute on function my_transcript_enabled() to authenticated;
