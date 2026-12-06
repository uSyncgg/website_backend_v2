-- notifications_select_own: an account reads its own notifications and nobody else's.
begin;
select plan(2);

insert into public.users (id, email) values
    ('00000000-0000-0000-0000-00000000000a', 'own@example.com'),
    ('00000000-0000-0000-0000-00000000000b', 'other@example.com');
insert into public.notifications (id, account_id, type) values
    ('10000000-0000-0000-0000-00000000000a', '00000000-0000-0000-0000-00000000000a', 'match_ready'),
    ('10000000-0000-0000-0000-00000000000b', '00000000-0000-0000-0000-00000000000b', 'match_ready');

set local role authenticated;
set local request.jwt.claims = '{"sub": "00000000-0000-0000-0000-00000000000a", "role": "authenticated"}';

select results_eq(
    'select id from public.notifications',
    $$ values ('10000000-0000-0000-0000-00000000000a'::uuid) $$,
    'an account sees its own notifications and not another account''s'
);

set local role anon;
set local request.jwt.claims = '{"role": "anon"}';

select throws_ok(
    'select id from public.notifications',
    '42501',
    null,
    'anon can''t read notifications'
);

select * from finish();
rollback;
