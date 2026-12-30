-- Log a pattern occurrence (creating the pattern if missing, inserting the
-- occurrence, and updating occurrence_count / last_seen_at) in one call (#213).
--
-- Previously these were separate requests, so a failed occurrence insert left
-- an empty pattern behind, and a failed count update left the occurrence saved
-- with too low a count so a retry duplicated it. Security invoker, so the row
-- policies on entries, patterns, and pattern_occurrences still apply.
create function log_occurrence(
    p_pattern_name text,
    p_entry_id     uuid,
    p_date         date,
    p_thoughts     text,
    p_emotions     text,
    p_behaviors    text,
    p_sensations   text,
    p_intensity    int default null,
    p_trigger      text default null,
    p_notes        text default null
)
returns uuid
language plpgsql
volatile
security invoker
set search_path = public
as $$
declare
    v_pattern_id    uuid;
    v_occurrence_id uuid;
begin
    if not exists (
        select 1 from entries where id = p_entry_id and user_id = auth.uid()
    ) then
        raise exception 'entry not found: %', p_entry_id using errcode = 'P0002';
    end if;

    insert into patterns (
        user_id,
        name,
        typical_thoughts,
        typical_emotions,
        typical_behaviors,
        typical_sensations,
        occurrence_count,
        last_seen_at
    )
    values (
        auth.uid(),
        p_pattern_name,
        p_thoughts,
        p_emotions,
        p_behaviors,
        p_sensations,
        1,
        now()
    )
    on conflict (user_id, lower(name)) do update
        set occurrence_count = patterns.occurrence_count + 1,
            last_seen_at = now()
    returning id into v_pattern_id;

    insert into pattern_occurrences (
        user_id,
        pattern_id,
        entry_id,
        date,
        thoughts,
        emotions,
        behaviors,
        sensations,
        intensity,
        trigger,
        notes
    )
    values (
        auth.uid(),
        v_pattern_id,
        p_entry_id,
        p_date,
        p_thoughts,
        p_emotions,
        p_behaviors,
        p_sensations,
        p_intensity,
        p_trigger,
        p_notes
    )
    returning id into v_occurrence_id;

    return v_occurrence_id;
end;
$$;
revoke all on function log_occurrence(text, uuid, date, text, text, text, text, int, text, text) from public, anon;
grant execute on function log_occurrence(text, uuid, date, text, text, text, text, int, text, text) to authenticated;
