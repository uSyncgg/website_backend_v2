-- chat_members_receive (ADR backend-0002): only an open chat's members receive its broadcasts,
-- and no browser can send one. Realtime sets realtime.topic to the channel being joined.
begin;
select plan(6);

insert into public.users (id, email) values
    ('00000000-0000-0000-0000-00000000000a', 'member@example.com'),
    ('00000000-0000-0000-0000-00000000000b', 'outsider@example.com');
insert into public.profiles (id, public_id, account_id, type, username, canonical_username) values
    ('20000000-0000-0000-0000-00000000000a', 'rls-test-member', '00000000-0000-0000-0000-00000000000a', 'player', 'rls-test-member', 'rls-test-member');
insert into public.chats (id, kind, closed_at) values
    ('30000000-0000-0000-0000-00000000000a', 'match', null),
    ('30000000-0000-0000-0000-00000000000b', 'match', now());
insert into public.chat_members (chat_id, profile_id, account_id, role)
select id, '20000000-0000-0000-0000-00000000000a', '00000000-0000-0000-0000-00000000000a', 'player'
from public.chats
where id in ('30000000-0000-0000-0000-00000000000a', '30000000-0000-0000-0000-00000000000b');
insert into realtime.messages (topic, extension, event, private) values
    ('chat:30000000-0000-0000-0000-00000000000a', 'broadcast', 'message', true),
    ('chat:30000000-0000-0000-0000-00000000000b', 'broadcast', 'message', true);

prepare receive as
    select event from realtime.messages where topic = (select realtime.topic());
prepare send as
    insert into realtime.messages (topic, extension, event, private)
    values ((select realtime.topic()), 'broadcast', 'message', true);

-- The member, on their open chat
set local role authenticated;
set local request.jwt.claims = '{"sub": "00000000-0000-0000-0000-00000000000a", "role": "authenticated"}';
set local realtime.topic = 'chat:30000000-0000-0000-0000-00000000000a';

select isnt_empty('receive', 'a chat member receives an open chat''s broadcasts');
select throws_ok('send', '42501', 'new row violates row-level security policy for table "messages"', 'a chat member can''t broadcast');

-- The member, on their closed chat
set local realtime.topic = 'chat:30000000-0000-0000-0000-00000000000b';

select is_empty('receive', 'a chat member doesn''t receive a closed chat''s broadcasts');

-- Someone else, on the open chat
set local request.jwt.claims = '{"sub": "00000000-0000-0000-0000-00000000000b", "role": "authenticated"}';
set local realtime.topic = 'chat:30000000-0000-0000-0000-00000000000a';

select is_empty('receive', 'a non-member doesn''t receive an open chat''s broadcasts');

-- Logged out, on the open chat
set local role anon;
set local request.jwt.claims = '{"role": "anon"}';

select is_empty('receive', 'anon doesn''t receive an open chat''s broadcasts');
select throws_ok('send', '42501', 'new row violates row-level security policy for table "messages"', 'anon can''t broadcast');

select * from finish();
rollback;
