-- Browsers get notifications straight from Realtime, skipping the backend's access checks (ADR 0001).
-- Only this policy stops one account from reading another's.
begin;
\ir helpers/accounts.psql
select plan(2);

select
    pg_temp.create_account('owner@example.com') as owner_account_id,
    pg_temp.create_account('other@example.com') as other_account_id,
    gen_random_uuid() as owner_notification_id
\gset

insert into public.notifications (id, account_id, type) values
    (:'owner_notification_id', :'owner_account_id', 'match_ready'),
    (gen_random_uuid(), :'other_account_id', 'match_ready');

select pg_temp.log_in_as(:'owner_account_id');
select results_eq(
    'select id from public.notifications',
    array[:'owner_notification_id'::uuid],
    'an account sees its own notifications and not another account''s'
);

select pg_temp.log_out();
select throws_ok(
    'select id from public.notifications',
    '42501',
    null,
    'anon can''t read notifications'
);

select * from finish();
rollback;
