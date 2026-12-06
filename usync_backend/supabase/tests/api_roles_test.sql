-- ADR 0001: anon and authenticated get no data access, apart from the allowlists below.
begin;
select plan(1);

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

select * from finish();
rollback;
