-- Save an entry and its search embedding in one statement (#211).
--
-- They used to be two requests, so a failed second one left an entry that
-- search could not find. Security invoker, so the policies on both tables
-- still apply.
create function save_entry(
    p_date       date,
    p_summary    text,
    p_mood       text,
    p_transcript jsonb,
    p_embedding  extensions.vector(1536)
)
returns uuid
language sql
volatile
security invoker
set search_path = public, extensions
as $$
    with entry as (
        insert into entries (user_id, date, summary, mood, transcript)
        values (auth.uid(), p_date, p_summary, p_mood, p_transcript)
        returning id, user_id, summary
    )
    insert into entry_embeddings (entry_id, user_id, embedding, content)
    select id, user_id, p_embedding, summary from entry
    returning entry_id;
$$;
revoke all on function save_entry(date, text, text, jsonb, extensions.vector) from public, anon;
grant execute on function save_entry(date, text, text, jsonb, extensions.vector) to authenticated;
