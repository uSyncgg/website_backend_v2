-- Anyone can query Supabase's public API, so one stray grant can expose wallet or chat data (ADR 0001).
-- Alembic autogenerate can't see grants or RLS, so nothing else would catch it.
begin;
select plan(3);

select is_empty(
    $$
        select relname
        from pg_class
        where relnamespace = 'public'::regnamespace
          and relkind in ('r', 'p')
          and not relrowsecurity
    $$,
    'every public table has RLS enabled'
);

-- Effective privileges, because a grant to PUBLIC or on one column exposes data just the same.
select set_eq(
    $$
        select role, relname::text, privilege
        from pg_class
        cross join unnest(array['anon', 'authenticated']) as role
        cross join unnest(array['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN']) as privilege
        where relnamespace = 'public'::regnamespace
          and relkind in ('r', 'p', 'v', 'm', 'f')
          and case
              when privilege in ('SELECT', 'INSERT', 'UPDATE', 'REFERENCES') then has_any_column_privilege(role, pg_class.oid, privilege)
              else has_table_privilege(role, pg_class.oid, privilege)
          end
    $$,
    $$ values ('authenticated', 'notifications', 'SELECT') $$,
    'API roles hold only allowlisted privileges on public tables'
);

select set_eq(
    $$
        select role, proname || '(' || oidvectortypes(proargtypes) || ')'
        from pg_proc
        cross join unnest(array['anon', 'authenticated']) as role
        where pronamespace = 'public'::regnamespace
          and has_function_privilege(role, pg_proc.oid, 'EXECUTE')
    $$,
    $$ values ('authenticated', 'is_open_chat_member(text)') $$,
    'API roles can execute only allowlisted public functions'
);

select * from finish();
rollback;
