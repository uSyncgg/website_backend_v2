-- Reference rows copied from prod on 2026-12-05 with prod's IDs (ADR backend-0003).
-- Generated once. Change these rows with a new migration, never by regenerating this file.

INSERT INTO public.games ("id", "key", "name", "sort_order") VALUES
    (1, 'call_of_duty', 'Call of Duty', 1),
    (2, 'warzone', 'Warzone', 2),
    (3, 'halo', 'Halo', 3),
    (4, 'cs2', 'CS2', 4),
    (5, 'league_of_legends', 'League of Legends', 5),
    (6, 'rocket_league', 'Rocket League', 6),
    (7, 'valorant', 'Valorant', 7);

SELECT setval(pg_get_serial_sequence('public.games', 'id'), (SELECT max(id) FROM public.games)) WHERE pg_get_serial_sequence('public.games', 'id') IS NOT NULL;

INSERT INTO public.game_titles ("id", "game_id", "key", "name", "release_year") VALUES
    (1, 1, 'modern_warfare_4', 'Modern Warfare 4', 2026),
    (2, 1, 'black_ops_7', 'Black Ops 7', 2025),
    (3, 1, 'black_ops_6', 'Black Ops 6', 2024),
    (4, 1, 'modern_warfare_iii', 'Modern Warfare III', 2023),
    (5, 1, 'modern_warfare_ii', 'Modern Warfare II', 2022),
    (6, 1, 'vanguard', 'Vanguard', 2021),
    (7, 1, 'black_ops_cold_war', 'Black Ops Cold War', 2020),
    (8, 1, 'modern_warfare_2019', 'Modern Warfare (2019)', 2019),
    (9, 1, 'call_of_duty_mobile', 'Call of Duty: Mobile', 2019),
    (10, 1, 'black_ops_4', 'Black Ops 4', 2018),
    (11, 1, 'wwii', 'WWII', 2017),
    (12, 1, 'infinite_warfare', 'Infinite Warfare', 2016),
    (13, 1, 'modern_warfare_remastered', 'Modern Warfare Remastered', 2016),
    (14, 1, 'black_ops_iii', 'Black Ops III', 2015),
    (15, 1, 'advanced_warfare', 'Advanced Warfare', 2014),
    (16, 1, 'ghosts', 'Ghosts', 2013),
    (17, 1, 'black_ops_ii', 'Black Ops II', 2012),
    (18, 1, 'modern_warfare_3', 'Modern Warfare 3', 2011),
    (19, 1, 'black_ops', 'Black Ops', 2010),
    (20, 1, 'modern_warfare_2', 'Modern Warfare 2', 2009),
    (21, 1, 'world_at_war', 'World at War', 2008),
    (22, 1, 'call_of_duty_4_modern_warfare', 'Call of Duty 4: Modern Warfare', 2007),
    (23, 1, 'call_of_duty_3', 'Call of Duty 3', 2006),
    (24, 1, 'call_of_duty_2', 'Call of Duty 2', 2005),
    (25, 1, 'call_of_duty_finest_hour', 'Call of Duty: Finest Hour', 2004),
    (26, 1, 'call_of_duty_united_offensive', 'Call of Duty: United Offensive', 2004),
    (27, 1, 'call_of_duty', 'Call of Duty', 2003),
    (28, 3, 'halo_campaign_evolved', 'Halo: Campaign Evolved', 2026),
    (29, 3, 'halo_infinite', 'Halo Infinite', 2021),
    (30, 3, 'halo_wars_2', 'Halo Wars 2', 2017),
    (31, 3, 'halo_5_guardians', 'Halo 5: Guardians', 2015),
    (32, 3, 'halo_the_master_chief_collection', 'Halo: The Master Chief Collection', 2014),
    (33, 3, 'halo_4', 'Halo 4', 2012),
    (34, 3, 'halo_combat_evolved_anniversary', 'Halo: Combat Evolved Anniversary', 2011),
    (35, 3, 'halo_reach', 'Halo: Reach', 2010),
    (36, 3, 'halo_3_odst', 'Halo 3: ODST', 2009),
    (37, 3, 'halo_wars', 'Halo Wars', 2009),
    (38, 3, 'halo_3', 'Halo 3', 2007),
    (39, 3, 'halo_2', 'Halo 2', 2004),
    (40, 3, 'halo_combat_evolved', 'Halo: Combat Evolved', 2001);

SELECT setval(pg_get_serial_sequence('public.game_titles', 'id'), (SELECT max(id) FROM public.game_titles)) WHERE pg_get_serial_sequence('public.game_titles', 'id') IS NOT NULL;

INSERT INTO public.bracket_formats ("key", "label", "description", "has_final", "min_entrants", "enabled", "sort_order") VALUES
    ('double_elim', 'Double Elimination', 'Winners and losers brackets - lose twice to be out.', true, 2, true, 2),
    ('round_robin', 'Round Robin', 'Everyone plays everyone once. Best for small groups and leagues.', false, 2, true, 3),
    ('single_elim', 'Single Elimination', 'Lose once and you''re out. Fast, classic bracket.', true, 2, true, 1),
    ('swiss', 'Swiss', 'A set number of rounds; each round pairs teams with the same record.', false, 2, true, 4);

INSERT INTO public.game_modes ("id", "game_id", "key", "name") VALUES
    (3, 1, 'hardpoint', 'Hardpoint'),
    (4, 1, 'search_and_destroy', 'Search and Destroy');

SELECT setval(pg_get_serial_sequence('public.game_modes', 'id'), (SELECT max(id) FROM public.game_modes)) WHERE pg_get_serial_sequence('public.game_modes', 'id') IS NOT NULL;

INSERT INTO public.game_title_modes ("title_id", "mode_id") VALUES
    (1, 3),
    (1, 4),
    (2, 3),
    (2, 4),
    (3, 3),
    (3, 4),
    (4, 3),
    (4, 4),
    (5, 3),
    (5, 4),
    (6, 3),
    (6, 4),
    (7, 3),
    (7, 4),
    (8, 3),
    (8, 4),
    (9, 3),
    (9, 4),
    (10, 3),
    (10, 4),
    (11, 3),
    (11, 4),
    (12, 3),
    (12, 4),
    (13, 4),
    (14, 3),
    (14, 4),
    (15, 3),
    (15, 4),
    (16, 3),
    (16, 4),
    (17, 4),
    (18, 4),
    (19, 4),
    (20, 4),
    (21, 4),
    (22, 4),
    (23, 4),
    (24, 4),
    (25, 4),
    (26, 4),
    (27, 4);

INSERT INTO public.rulesets ("id", "game_id", "game_title_id", "key", "name", "url", "sort_order") VALUES
    (1, 1, NULL, 'cdl', 'CDL Competitive Settings', 'https://callofdutyleague.com/en-us/competitive-settings', 1),
    (2, 1, NULL, 'codagent', 'CodAgent', 'https://esportsagent.gg/rules', 2),
    (3, 1, 1, 'codagent_mw4', 'CodAgent – Modern Warfare 4', 'https://esportsagent.gg/rules/modern-warfare-4', 3),
    (4, 1, 1, 'checkmate_mw4', 'Checkmate Gaming – Modern Warfare 4', 'https://www.checkmategaming.com/ladder/cross-platform/call-of-duty-modern-warfare-4/rules', 4),
    (5, 1, 1, 'consolekings_mw4', 'ConsoleKings – Modern Warfare 4', 'https://www.consolekings.com/ladder/cross-platform/call-of-duty-mw4?tab=tournament&innerTab=rules', 5);

SELECT setval(pg_get_serial_sequence('public.rulesets', 'id'), (SELECT max(id) FROM public.rulesets)) WHERE pg_get_serial_sequence('public.rulesets', 'id') IS NOT NULL;

-- System ledger accounts. Balances start at zero on a fresh database.
INSERT INTO public.ledger_accounts ("id", "type") VALUES
    ('54d1b989-4843-4844-a8bf-254ec05864bc', 'external'),
    ('71fc2dfe-36c2-4b7d-96da-897417ec6d14', 'platform_revenue');
