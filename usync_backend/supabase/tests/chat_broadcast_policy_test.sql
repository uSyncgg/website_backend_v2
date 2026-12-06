-- Browsers connect to chat channels directly, skipping the backend (ADR backend-0002). Without these rules,
-- outsiders could read private chats, and anyone could send messages that skip the backend's filter.
begin;
\ir helpers/accounts.psql
select plan(7);

select
    pg_temp.create_account('member@example.com') as member_account_id,
    pg_temp.create_account('outsider@example.com') as outsider_account_id,
    gen_random_uuid() as member_profile_id,
    gen_random_uuid() as open_chat_id,
    gen_random_uuid() as closed_chat_id
\gset
\set open_chat_topic chat: :open_chat_id
\set closed_chat_topic chat: :closed_chat_id
\set broadcast_denied 'new row violates row-level security policy for table "messages"'

insert into public.profiles (id, public_id, account_id, type, username, canonical_username) values
    (:'member_profile_id', 'rls-test-member', :'member_account_id', 'player', 'rls-test-member', 'rls-test-member');
insert into public.chats (id, kind, closed_at) values
    (:'open_chat_id', 'match', null),
    (:'closed_chat_id', 'match', now());
insert into public.chat_members (chat_id, profile_id, account_id, role) values
    (:'open_chat_id', :'member_profile_id', :'member_account_id', 'player'),
    (:'closed_chat_id', :'member_profile_id', :'member_account_id', 'player');
insert into realtime.messages (topic, extension, event, private) values
    (:'open_chat_topic', 'broadcast', 'message', true),
    (:'closed_chat_topic', 'broadcast', 'message', true);

prepare receive as
    select event from realtime.messages where topic = (select realtime.topic());
prepare send as
    insert into realtime.messages (topic, extension, event, private)
    values ((select realtime.topic()), 'broadcast', 'message', true);

-- The send attempts below can't try every role and chat, so a policy for an untried case would slip past them.
select is_empty(
    $$
        select policyname
        from pg_policies
        where schemaname = 'realtime'
          and tablename = 'messages'
          and cmd in ('INSERT', 'ALL')
    $$,
    'no policy lets anyone broadcast'
);

select pg_temp.log_in_as(:'member_account_id');
set local realtime.topic = :'open_chat_topic';
select isnt_empty('receive', 'a chat member receives an open chat''s broadcasts');
select throws_ok('send', '42501', :'broadcast_denied', 'a chat member can''t broadcast');

set local realtime.topic = :'closed_chat_topic';
select is_empty('receive', 'a chat member doesn''t receive a closed chat''s broadcasts');

select pg_temp.log_in_as(:'outsider_account_id');
set local realtime.topic = :'open_chat_topic';
select is_empty('receive', 'a non-member doesn''t receive an open chat''s broadcasts');

select pg_temp.log_out();
select is_empty('receive', 'anon doesn''t receive an open chat''s broadcasts');
select throws_ok('send', '42501', :'broadcast_denied', 'anon can''t broadcast');

select * from finish();
rollback;
