-- Store only SHA-256 hashes of bearer credentials (SEC-016, #157).
--
-- connector_tokens.token, oauth_refresh_tokens.token and
-- oauth_registered_clients.client_secret now hold the lowercase hex SHA-256 of
-- the credential. Existing credentials keep working: they are hashed in place.
-- The values are 256-bit random strings, so they need no salt or slow hash.
--
-- The functions keep taking the raw credential, so an MCP server from before
-- this change that is already running keeps working. One that restarts after
-- this migration takes the hashes it loads for raw values: it refuses OAuth
-- refreshes and valid client secrets, and accepts a stored secret hash as the
-- secret. Fix forward instead of rolling back.

create function credential_hash(p_credential text)
returns text
language sql
immutable
strict
set search_path = pg_catalog
as $$
    select encode(sha256(convert_to(p_credential, 'UTF8')), 'hex');
$$;

create function hash_token_on_insert()
returns trigger
language plpgsql
set search_path = public
as $$
begin
    new.token := credential_hash(new.token);
    return new;
end;
$$;

-- The server saves clients from memory, where it holds only the hash, so a
-- value that already is one is kept. Raw secrets are 43 characters.
create function hash_client_secret_on_write()
returns trigger
language plpgsql
set search_path = public
as $$
begin
    if new.client_secret !~ '^[0-9a-f]{64}$' then
        new.client_secret := credential_hash(new.client_secret);
    end if;
    return new;
end;
$$;

-- Created before the rows are converted: each lock holds back concurrent
-- inserts and upserts, which then go through the trigger. A connector look-up
-- or refresh-token delete that waits on these locks still compares the raw
-- value and finds no row, so that one request is refused. A refused look-up
-- succeeds on retry; a refused OAuth refresh may need a reconnect.
create trigger connector_tokens_hash_token
    before insert on connector_tokens
    for each row execute function hash_token_on_insert();
create trigger oauth_refresh_tokens_hash_token
    before insert on oauth_refresh_tokens
    for each row execute function hash_token_on_insert();
create trigger oauth_registered_clients_hash_secret
    before insert or update of client_secret on oauth_registered_clients
    for each row execute function hash_client_secret_on_write();

update connector_tokens set token = credential_hash(token)
 where token !~ '^[0-9a-f]{64}$';
update oauth_refresh_tokens set token = credential_hash(token)
 where token !~ '^[0-9a-f]{64}$';
update oauth_registered_clients set client_secret = credential_hash(client_secret)
 where client_secret !~ '^[0-9a-f]{64}$';

-- Always hashes the argument, so a stored value presented as a token misses.
create or replace function lookup_connector_token(p_token text)
returns uuid
language sql
volatile
security definer
set search_path = public
as $$
    with hit as (
        update connector_tokens
           set last_used_at = now()
         where token = credential_hash(p_token)
           and revoked_at is null
           and (expires_at is null or expires_at > now())
        returning user_id
    )
    select user_id from hit limit 1;
$$;

create or replace function delete_oauth_refresh_token(p_token text)
returns boolean
language sql
volatile
security definer
set search_path = public
as $$
    with deleted as (
        delete from oauth_refresh_tokens where token = credential_hash(p_token) returning 1
    )
    select exists (select 1 from deleted);
$$;

comment on column connector_tokens.token is 'SHA-256 (lowercase hex) of the token, never the token itself.';
comment on column oauth_refresh_tokens.token is 'SHA-256 (lowercase hex) of the token, never the token itself.';
comment on column oauth_registered_clients.client_secret is 'SHA-256 (lowercase hex) of the secret, never the secret itself.';
