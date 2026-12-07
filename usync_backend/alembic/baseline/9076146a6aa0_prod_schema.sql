-- Prod's public schema, dumped once on 2026-12-05 with `supabase db dump` (CLI 3.5.0).
-- Baseline of Alembic revision 9076146a6aa0 (ADR backend-0003). Never edit or regenerate:
-- every schema change from here is a new Alembic migration.



SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;


COMMENT ON SCHEMA "public" IS 'standard public schema';



CREATE EXTENSION IF NOT EXISTS "btree_gist" WITH SCHEMA "extensions";






CREATE EXTENSION IF NOT EXISTS "pg_stat_statements" WITH SCHEMA "extensions";






CREATE EXTENSION IF NOT EXISTS "pgcrypto" WITH SCHEMA "extensions";






CREATE EXTENSION IF NOT EXISTS "supabase_vault" WITH SCHEMA "vault";






CREATE EXTENSION IF NOT EXISTS "uuid-ossp" WITH SCHEMA "extensions";






CREATE TYPE "public"."link_platform" AS ENUM (
    'twitch',
    'twitter',
    'youtube',
    'kick',
    'discord',
    'instagram',
    'cmg',
    'gankster',
    'faceit',
    'battlefy'
);


ALTER TYPE "public"."link_platform" OWNER TO "postgres";


CREATE TYPE "public"."profile_type" AS ENUM (
    'player',
    'host',
    'venue',
    'org'
);


ALTER TYPE "public"."profile_type" OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."chat_messages_no_update"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    AS $$
        BEGIN
            RAISE EXCEPTION 'Chat messages are never edited';
        END
        $$;


ALTER FUNCTION "public"."chat_messages_no_update"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."delete_subtype_chat"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    AS $$
        BEGIN
            DELETE FROM chats WHERE id = OLD.chat_id;
            RETURN NULL;
        END
        $$;


ALTER FUNCTION "public"."delete_subtype_chat"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."is_open_chat_member"("topic" "text") RETURNS boolean
    LANGUAGE "sql" STABLE SECURITY DEFINER
    SET "search_path" TO ''
    AS $$
            SELECT EXISTS (
                SELECT 1
                FROM public.chat_members m
                JOIN public.chats c ON c.id = m.chat_id
                WHERE m.account_id = (SELECT auth.uid())
                  AND c.closed_at IS NULL
                  AND 'chat:' || c.id::text = topic
            )
        $$;


ALTER FUNCTION "public"."is_open_chat_member"("topic" "text") OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."ledger_accounts_guard"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Ledger accounts are never deleted';
            END IF;
            IF NEW.type <> OLD.type OR NEW.wallet_id IS DISTINCT FROM OLD.wallet_id OR NEW.event_id IS DISTINCT FROM OLD.event_id THEN
                RAISE EXCEPTION 'A ledger account''s type and owner never change';
            END IF;
            IF NEW.balance_cents <> OLD.balance_cents AND current_setting('usync.ledger_posting', true) IS DISTINCT FROM 'on' THEN
                RAISE EXCEPTION 'Balances only change by posting ledger lines';
            END IF;
            RETURN NEW;
        END $$;


ALTER FUNCTION "public"."ledger_accounts_guard"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."ledger_append_only"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only: post a new transaction to correct it', TG_TABLE_NAME;
        END $$;


ALTER FUNCTION "public"."ledger_append_only"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."ledger_assert_balanced"("txn" "uuid") RETURNS "void"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
        DECLARE
            total bigint;
            lines int;
        BEGIN
            SELECT coalesce(sum(amount_cents), 0), count(*) INTO total, lines FROM ledger_lines WHERE transaction_id = txn;
            IF lines < 2 OR total <> 0 THEN
                RAISE EXCEPTION 'Ledger transaction % does not balance (% lines, sum %)', txn, lines, total;
            END IF;
        END $$;


ALTER FUNCTION "public"."ledger_assert_balanced"("txn" "uuid") OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."ledger_lines_check"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
        BEGIN
            PERFORM ledger_assert_balanced(NEW.transaction_id);
            RETURN NULL;
        END $$;


ALTER FUNCTION "public"."ledger_lines_check"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."ledger_post_line"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
    DECLARE
        acct ledger_accounts%ROWTYPE;
        frozen timestamptz;
    BEGIN
        PERFORM set_config('usync.ledger_posting', 'on', true);
        UPDATE ledger_accounts SET balance_cents = balance_cents + NEW.amount_cents
            WHERE id = NEW.ledger_account_id RETURNING * INTO acct;
        PERFORM set_config('usync.ledger_posting', 'off', true);
        IF acct.balance_cents < 0 AND acct.event_id IS NOT NULL THEN
            RAISE EXCEPTION 'Event ledger account % would go below zero', acct.id USING ERRCODE = 'check_violation';
        END IF;
        IF acct.balance_cents < 0 AND acct.type = 'wallet_pending_withdrawal' THEN
            RAISE EXCEPTION 'Pending withdrawal account % would go below zero', acct.id USING ERRCODE = 'check_violation';
        END IF;
        IF acct.balance_cents < 0 AND acct.wallet_id IS NOT NULL THEN
            SELECT frozen_at INTO frozen FROM wallets WHERE id = acct.wallet_id;
            IF frozen IS NULL THEN
                RAISE EXCEPTION 'Insufficient funds in ledger account %', acct.id USING ERRCODE = 'check_violation';
            END IF;
        END IF;
        RETURN NULL;
    END $$;


ALTER FUNCTION "public"."ledger_post_line"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."ledger_transactions_check"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
        BEGIN
            PERFORM ledger_assert_balanced(NEW.id);
            RETURN NULL;
        END $$;


ALTER FUNCTION "public"."ledger_transactions_check"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."payout_structure_valid"("p" "jsonb") RETURNS boolean
    LANGUAGE "plpgsql" IMMUTABLE
    SET "search_path" TO 'public'
    AS $$
        DECLARE
            v jsonb;
            share numeric;
            prev numeric := 10000;
            total numeric := 0;
        BEGIN
            IF p IS NULL THEN
                RETURN true;
            END IF;
            IF jsonb_typeof(p) <> 'array' OR jsonb_array_length(p) NOT BETWEEN 1 AND 16 THEN
                RETURN false;
            END IF;
            FOR v IN SELECT value FROM jsonb_array_elements(p) WITH ORDINALITY AS e(value, i) ORDER BY i LOOP
                IF jsonb_typeof(v) <> 'number' THEN
                    RETURN false;
                END IF;
                share := v::text::numeric;
                IF share <> trunc(share) OR share < 100 OR share > prev THEN
                    RETURN false;
                END IF;
                prev := share;
                total := total + share;
            END LOOP;
            RETURN total = 10000;
        END $$;


ALTER FUNCTION "public"."payout_structure_valid"("p" "jsonb") OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."profiles_open_wallet"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
        BEGIN
            INSERT INTO wallets (account_id) VALUES (NEW.account_id) ON CONFLICT (account_id) DO NOTHING;
            RETURN NULL;
        END $$;


ALTER FUNCTION "public"."profiles_open_wallet"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."set_updated_at"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    AS $$
          BEGIN
            NEW.updated_at = now();
            RETURN NEW;
          END;
          $$;


ALTER FUNCTION "public"."set_updated_at"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."wallets_open_accounts"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
    BEGIN
        INSERT INTO ledger_accounts (type, wallet_id) VALUES ('wallet_deposited', NEW.id), ('wallet_earnings', NEW.id), ('wallet_pending_withdrawal', NEW.id);
        RETURN NULL;
    END $$;


ALTER FUNCTION "public"."wallets_open_accounts"() OWNER TO "postgres";


CREATE OR REPLACE FUNCTION "public"."wallets_unfreeze_guard"() RETURNS "trigger"
    LANGUAGE "plpgsql"
    SET "search_path" TO 'public'
    AS $$
        BEGIN
            IF OLD.frozen_at IS NOT NULL AND NEW.frozen_at IS NULL
               AND EXISTS (SELECT 1 FROM ledger_accounts WHERE wallet_id = NEW.id AND balance_cents < 0) THEN
                RAISE EXCEPTION 'Wallet % is below zero, so it stays frozen', NEW.id;
            END IF;
            RETURN NEW;
        END $$;


ALTER FUNCTION "public"."wallets_unfreeze_guard"() OWNER TO "postgres";

SET default_tablespace = '';

SET default_table_access_method = "heap";


CREATE TABLE IF NOT EXISTS "public"."admin_audit_log" (
    "id" bigint NOT NULL,
    "admin_id" "uuid",
    "admin_email" character varying NOT NULL,
    "action" character varying NOT NULL,
    "details" "jsonb",
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL
);


ALTER TABLE "public"."admin_audit_log" OWNER TO "postgres";


ALTER TABLE "public"."admin_audit_log" ALTER COLUMN "id" ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME "public"."admin_audit_log_id_seq"
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);



CREATE TABLE IF NOT EXISTS "public"."admins" (
    "user_id" "uuid" NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "can_manage_money" boolean DEFAULT false NOT NULL
);


ALTER TABLE "public"."admins" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."alembic_version" (
    "version_num" character varying(32) NOT NULL
);


ALTER TABLE "public"."alembic_version" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."bracket_entries" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "profile_id" "uuid",
    "team_id" "uuid",
    "name" character varying NOT NULL,
    "status" character varying DEFAULT 'signed_up'::character varying NOT NULL,
    "email" character varying DEFAULT ''::character varying NOT NULL,
    "answers" "jsonb" DEFAULT '{}'::"jsonb" NOT NULL,
    "pass_name" character varying,
    "registered_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "pay_mode" "text",
    CONSTRAINT "ck_bracket_entries_pay_mode" CHECK ((("pay_mode" IS NULL) OR ("pay_mode" = ANY (ARRAY['team'::"text", 'each'::"text"])))),
    CONSTRAINT "ck_bracket_entries_status" CHECK ((("status")::"text" = ANY ((ARRAY['signed_up'::character varying, 'needs_players'::character varying])::"text"[])))
);


ALTER TABLE "public"."bracket_entries" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."bracket_entry_players" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "entry_id" "uuid" NOT NULL,
    "team_id" "uuid",
    "profile_id" "uuid",
    "added_at" timestamp with time zone DEFAULT "now"() NOT NULL
);


ALTER TABLE "public"."bracket_entry_players" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."bracket_event_admins" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "profile_id" "uuid" NOT NULL,
    "status" character varying DEFAULT 'pending'::character varying NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_bracket_event_admins_status" CHECK ((("status")::"text" = ANY ((ARRAY['pending'::character varying, 'accepted'::character varying])::"text"[])))
);


ALTER TABLE "public"."bracket_event_admins" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."bracket_events" (
    "id" "uuid" NOT NULL,
    "public_id" character varying NOT NULL,
    "host_profile_id" "uuid",
    "name" character varying NOT NULL,
    "event_type" character varying NOT NULL,
    "format" character varying NOT NULL,
    "team_size" integer NOT NULL,
    "best_of" integer NOT NULL,
    "max_entrants" integer,
    "starts_at" timestamp with time zone NOT NULL,
    "location_type" character varying DEFAULT 'online'::character varying NOT NULL,
    "venue" character varying DEFAULT ''::character varying NOT NULL,
    "entry_fee" character varying DEFAULT 'Free'::character varying NOT NULL,
    "prize" character varying DEFAULT ''::character varying NOT NULL,
    "description" character varying DEFAULT ''::character varying NOT NULL,
    "rules" character varying DEFAULT ''::character varying NOT NULL,
    "registration_open" boolean DEFAULT true NOT NULL,
    "no_show_minutes" integer,
    "payments" "jsonb" DEFAULT '{}'::"jsonb" NOT NULL,
    "signup_form" "jsonb" DEFAULT '{}'::"jsonb" NOT NULL,
    "delays" "jsonb" DEFAULT '[]'::"jsonb" NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "final_best_of" integer,
    "min_entrants" integer,
    "platform" character varying DEFAULT 'pc_allowed'::character varying NOT NULL,
    "restrictions" "jsonb" DEFAULT '[]'::"jsonb" NOT NULL,
    "game_id" smallint NOT NULL,
    "game_title_id" integer,
    "game_mode_id" integer,
    "entry_fee_cents" integer,
    "prize_funding" "text",
    "guarantee_cents" integer,
    "host_cut_bps" smallint,
    "payout_structure" "jsonb",
    "platform_fee_bps" smallint DEFAULT 500 NOT NULL,
    "cancelled_at" timestamp with time zone,
    "cancel_reason" "text",
    "payout_due_at" timestamp with time zone,
    "paid_out_at" timestamp with time zone,
    "ruleset_id" integer,
    CONSTRAINT "ck_bracket_events_cancelled" CHECK (((("cancelled_at" IS NULL) = ("cancel_reason" IS NULL)) AND (("cancel_reason" IS NULL) OR ("cancel_reason" = ANY (ARRAY['host'::"text", 'min_entrants'::"text", 'admin'::"text"]))))),
    CONSTRAINT "ck_bracket_events_entry_fee" CHECK ((("entry_fee_cents" IS NULL) OR (("entry_fee_cents" >= 100) AND ("entry_fee_cents" <= 50000)))),
    CONSTRAINT "ck_bracket_events_guarantee" CHECK ((("guarantee_cents" IS NULL) OR (("guarantee_cents" > 0) AND (("guarantee_cents" % 100) = 0)))),
    CONSTRAINT "ck_bracket_events_host_cut" CHECK ((("host_cut_bps" IS NULL) OR (("host_cut_bps" >= 0) AND ("host_cut_bps" <= 5000)))),
    CONSTRAINT "ck_bracket_events_money" CHECK (((("prize_funding" IS NULL) AND ("entry_fee_cents" IS NULL) AND ("guarantee_cents" IS NULL) AND ("host_cut_bps" IS NULL) AND ("payout_structure" IS NULL)) OR (("prize_funding" = 'entry_funded'::"text") AND ("entry_fee_cents" IS NOT NULL) AND ("guarantee_cents" IS NULL) AND ("host_cut_bps" IS NOT NULL) AND ("payout_structure" IS NOT NULL)) OR (("prize_funding" = 'guaranteed'::"text") AND ("guarantee_cents" IS NOT NULL) AND ("host_cut_bps" IS NULL) AND ("payout_structure" IS NOT NULL)))),
    CONSTRAINT "ck_bracket_events_no_passes_with_fee" CHECK ((("entry_fee_cents" IS NULL) OR (("payments" -> 'enabled'::"text") IS DISTINCT FROM 'true'::"jsonb"))),
    CONSTRAINT "ck_bracket_events_paid_out" CHECK ((("paid_out_at" IS NULL) OR ("prize_funding" IS NOT NULL))),
    CONSTRAINT "ck_bracket_events_payout_structure" CHECK ("public"."payout_structure_valid"("payout_structure")),
    CONSTRAINT "ck_bracket_events_platform" CHECK ((("platform")::"text" = ANY ((ARRAY['pc_allowed'::character varying, 'console_only'::character varying])::"text"[]))),
    CONSTRAINT "ck_bracket_events_platform_fee" CHECK ((("platform_fee_bps" >= 0) AND ("platform_fee_bps" <= 10000))),
    CONSTRAINT "ck_bracket_events_team_size" CHECK ((("team_size" >= 1) AND ("team_size" <= 10))),
    CONSTRAINT "ck_bracket_events_type" CHECK ((("event_type")::"text" = ANY ((ARRAY['league'::character varying, 'lan'::character varying, 'tournament'::character varying])::"text"[])))
);


ALTER TABLE "public"."bracket_events" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."bracket_formats" (
    "key" character varying NOT NULL,
    "label" character varying NOT NULL,
    "description" character varying NOT NULL,
    "has_final" boolean NOT NULL,
    "min_entrants" smallint DEFAULT '2'::smallint NOT NULL,
    "enabled" boolean DEFAULT true NOT NULL,
    "sort_order" smallint DEFAULT '0'::smallint NOT NULL
);


ALTER TABLE "public"."bracket_formats" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."bracket_matches" (
    "id" "uuid" NOT NULL,
    "bracket_id" "uuid" NOT NULL,
    "code" character varying NOT NULL,
    "stage" character varying DEFAULT 'main'::character varying NOT NULL,
    "round" smallint NOT NULL,
    "slot" smallint NOT NULL,
    "best_of" smallint NOT NULL,
    "entry_a_id" "uuid",
    "entry_b_id" "uuid",
    "status" character varying DEFAULT 'pending'::character varying NOT NULL,
    "score_a" smallint,
    "score_b" smallint,
    "winner_entry_id" "uuid",
    "forfeit" boolean DEFAULT false NOT NULL,
    "locked" boolean DEFAULT false NOT NULL,
    "next_match_id" "uuid",
    "next_slot" character varying,
    "loser_next_match_id" "uuid",
    "loser_next_slot" character varying,
    "ready_at" timestamp with time zone,
    "completed_at" timestamp with time zone,
    "ruled" boolean DEFAULT false NOT NULL,
    CONSTRAINT "ck_bracket_matches_best_of" CHECK (((("best_of" >= 1) AND ("best_of" <= 9)) AND ((("best_of")::integer % 2) = 1))),
    CONSTRAINT "ck_bracket_matches_loser_next_slot" CHECK (((("loser_next_match_id" IS NULL) = ("loser_next_slot" IS NULL)) AND (("loser_next_slot" IS NULL) OR (("loser_next_slot")::"text" = ANY ((ARRAY['a'::character varying, 'b'::character varying])::"text"[]))))),
    CONSTRAINT "ck_bracket_matches_next_slot" CHECK (((("next_match_id" IS NULL) = ("next_slot" IS NULL)) AND (("next_slot" IS NULL) OR (("next_slot")::"text" = ANY ((ARRAY['a'::character varying, 'b'::character varying])::"text"[]))))),
    CONSTRAINT "ck_bracket_matches_scores" CHECK ((("score_a" >= 0) AND ("score_b" >= 0))),
    CONSTRAINT "ck_bracket_matches_stage" CHECK ((("stage")::"text" = ANY ((ARRAY['main'::character varying, 'winners'::character varying, 'losers'::character varying, 'grand'::character varying])::"text"[]))),
    CONSTRAINT "ck_bracket_matches_status" CHECK ((("status")::"text" = ANY ((ARRAY['pending'::character varying, 'ready'::character varying, 'complete'::character varying, 'bye'::character varying, 'empty'::character varying])::"text"[])))
);


ALTER TABLE "public"."bracket_matches" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."bracket_seeds" (
    "bracket_id" "uuid" NOT NULL,
    "entry_id" "uuid" NOT NULL,
    "seed" smallint NOT NULL,
    CONSTRAINT "ck_bracket_seeds_seed" CHECK (("seed" >= 1))
);


ALTER TABLE "public"."bracket_seeds" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."brackets" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "format" character varying NOT NULL,
    "status" character varying DEFAULT 'draft'::character varying NOT NULL,
    "created_by_profile_id" "uuid",
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "published_at" timestamp with time zone,
    "completed_at" timestamp with time zone,
    CONSTRAINT "ck_brackets_status" CHECK ((("status")::"text" = ANY ((ARRAY['draft'::character varying, 'published'::character varying, 'complete'::character varying])::"text"[])))
);


ALTER TABLE "public"."brackets" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."chat_members" (
    "chat_id" "uuid" NOT NULL,
    "profile_id" "uuid" NOT NULL,
    "account_id" "uuid" NOT NULL,
    "role" character varying NOT NULL,
    "joined_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "last_read_message_id" bigint,
    CONSTRAINT "ck_chat_members_role" CHECK ((("role")::"text" = ANY ((ARRAY['player'::character varying, 'admin'::character varying])::"text"[])))
);


ALTER TABLE "public"."chat_members" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."chat_messages" (
    "id" bigint NOT NULL,
    "chat_id" "uuid" NOT NULL,
    "sender_profile_id" "uuid",
    "sender_role" character varying NOT NULL,
    "body" "text" NOT NULL,
    "original_body" "text",
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_chat_messages_body_length" CHECK ((("char_length"("body") >= 1) AND ("char_length"("body") <= 500))),
    CONSTRAINT "ck_chat_messages_sender_role" CHECK ((("sender_role")::"text" = ANY ((ARRAY['player'::character varying, 'admin'::character varying, 'system'::character varying])::"text"[]))),
    CONSTRAINT "ck_chat_messages_system_sender" CHECK (((("sender_role")::"text" = 'system'::"text") = ("sender_profile_id" IS NULL)))
);


ALTER TABLE "public"."chat_messages" OWNER TO "postgres";


ALTER TABLE "public"."chat_messages" ALTER COLUMN "id" ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME "public"."chat_messages_id_seq"
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);



CREATE TABLE IF NOT EXISTS "public"."chats" (
    "id" "uuid" DEFAULT "gen_random_uuid"() NOT NULL,
    "kind" character varying NOT NULL,
    "opened_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "closes_at" timestamp with time zone,
    "closing_warned_at" timestamp with time zone,
    "closed_at" timestamp with time zone,
    CONSTRAINT "ck_chats_kind" CHECK ((("kind")::"text" = 'match'::"text"))
);


ALTER TABLE "public"."chats" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."cod_tournaments" (
    "date" character varying NOT NULL,
    "time" character varying NOT NULL,
    "entry" character varying NOT NULL,
    "region" character varying NOT NULL,
    "platforms" character varying NOT NULL,
    "requirements" character varying NOT NULL,
    "skill" character varying NOT NULL,
    "team_size" character varying NOT NULL,
    "gamemode" character varying NOT NULL,
    "series" character varying NOT NULL,
    "url" character varying NOT NULL,
    "is_1v1" boolean NOT NULL,
    "is_2v2" boolean NOT NULL,
    "is_3v3" boolean NOT NULL,
    "is_4v4" boolean NOT NULL,
    "is_na" boolean NOT NULL,
    "is_eu" boolean NOT NULL,
    "is_latam" boolean NOT NULL,
    "is_usa" boolean NOT NULL,
    "is_apac" boolean NOT NULL,
    "is_worldwide" boolean NOT NULL,
    "is_pc" boolean NOT NULL,
    "is_console" boolean NOT NULL,
    "is_all_platforms" boolean NOT NULL,
    "is_novice" boolean NOT NULL,
    "is_amateur" boolean NOT NULL,
    "is_expert" boolean NOT NULL,
    "is_agent" boolean NOT NULL,
    "is_master" boolean NOT NULL,
    "is_challenger" boolean NOT NULL,
    "is_all_skill" boolean NOT NULL,
    "is_free" boolean NOT NULL,
    "is_paid" boolean NOT NULL,
    "is_eco" boolean NOT NULL,
    "is_elite" boolean NOT NULL,
    "site_id" "uuid" NOT NULL,
    "site" character varying NOT NULL,
    "drop_val" boolean DEFAULT true NOT NULL,
    "starts_at" timestamp with time zone NOT NULL,
    "event_id" character varying NOT NULL
);


ALTER TABLE "public"."cod_tournaments" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."competitive_site_games" (
    "id" "uuid" NOT NULL,
    "game" character varying NOT NULL
);


ALTER TABLE "public"."competitive_site_games" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."competitive_sites" (
    "id" "uuid" NOT NULL,
    "name" character varying NOT NULL
);


ALTER TABLE "public"."competitive_sites" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."deposits" (
    "id" "uuid" DEFAULT "gen_random_uuid"() NOT NULL,
    "wallet_id" "uuid" NOT NULL,
    "amount_cents" bigint NOT NULL,
    "fee_cents" bigint NOT NULL,
    "stripe_payment_intent_id" "text" NOT NULL,
    "status" "text" DEFAULT 'pending'::"text" NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "completed_at" timestamp with time zone,
    "idempotency_key" "text" NOT NULL,
    CONSTRAINT "ck_deposits_fee" CHECK (("fee_cents" >= 0)),
    CONSTRAINT "ck_deposits_minimum" CHECK (("amount_cents" >= 500)),
    CONSTRAINT "ck_deposits_status" CHECK (("status" = ANY (ARRAY['pending'::"text", 'succeeded'::"text", 'failed'::"text", 'canceled'::"text", 'refunded'::"text", 'charged_back'::"text", 'refund_pending'::"text", 'refund_failed'::"text"])))
);


ALTER TABLE "public"."deposits" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."entry_payments" (
    "id" "uuid" DEFAULT "gen_random_uuid"() NOT NULL,
    "event_id" "uuid" NOT NULL,
    "entry_id" "uuid",
    "profile_id" "uuid",
    "payer_wallet_id" "uuid" NOT NULL,
    "covers" "text" NOT NULL,
    "amount_cents" bigint NOT NULL,
    "status" "text" DEFAULT 'paid'::"text" NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "refunded_at" timestamp with time zone,
    CONSTRAINT "ck_entry_payments_amount" CHECK (("amount_cents" > 0)),
    CONSTRAINT "ck_entry_payments_covers" CHECK (("covers" = ANY (ARRAY['team'::"text", 'player'::"text"]))),
    CONSTRAINT "ck_entry_payments_refunded_at" CHECK ((("status" = 'refunded'::"text") = ("refunded_at" IS NOT NULL))),
    CONSTRAINT "ck_entry_payments_status" CHECK (("status" = ANY (ARRAY['paid'::"text", 'refunded'::"text"])))
);


ALTER TABLE "public"."entry_payments" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."event_claims" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "account_id" "uuid" NOT NULL,
    "role" character varying NOT NULL,
    "description" character varying NOT NULL,
    "contact_method" character varying NOT NULL,
    "contact" character varying NOT NULL,
    "proof_path" character varying NOT NULL,
    "status" character varying DEFAULT 'pending'::character varying NOT NULL,
    "review_note" character varying,
    "reviewed_at" timestamp with time zone,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_event_claims_contact_method" CHECK ((("contact_method")::"text" = ANY ((ARRAY['email'::character varying, 'discord'::character varying, 'twitter'::character varying])::"text"[]))),
    CONSTRAINT "ck_event_claims_role" CHECK ((("role")::"text" = ANY ((ARRAY['owner'::character varying, 'organizer'::character varying, 'staff'::character varying, 'other'::character varying])::"text"[]))),
    CONSTRAINT "ck_event_claims_status" CHECK ((("status")::"text" = ANY ((ARRAY['pending'::character varying, 'approved'::character varying, 'rejected'::character varying])::"text"[])))
);


ALTER TABLE "public"."event_claims" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."event_issue_actions" (
    "id" "uuid" NOT NULL,
    "issue_id" "uuid" NOT NULL,
    "profile_id" "uuid",
    "action" character varying NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_event_issue_actions_action" CHECK ((("action")::"text" = ANY ((ARRAY['claim'::character varying, 'release'::character varying, 'dismiss'::character varying, 'resolve'::character varying, 'auto_resolve'::character varying])::"text"[])))
);


ALTER TABLE "public"."event_issue_actions" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."event_issues" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "match_id" "uuid",
    "type" character varying NOT NULL,
    "raised_by_entry_id" "uuid",
    "data" "jsonb" DEFAULT '{}'::"jsonb" NOT NULL,
    "status" character varying DEFAULT 'open'::character varying NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "claimed_by_profile_id" "uuid",
    "claimed_at" timestamp with time zone,
    "closed_by_profile_id" "uuid",
    "closed_at" timestamp with time zone,
    CONSTRAINT "ck_event_issues_status" CHECK ((("status")::"text" = ANY ((ARRAY['open'::character varying, 'claimed'::character varying, 'dismissed'::character varying, 'resolved'::character varying])::"text"[]))),
    CONSTRAINT "ck_event_issues_type" CHECK ((("type")::"text" = ANY ((ARRAY['dispute'::character varying, 'one_sided_report'::character varying, 'no_show'::character varying, 'post_advancement_dispute'::character varying, 'stalled_match'::character varying, 'admin_requested'::character varying])::"text"[])))
);


ALTER TABLE "public"."event_issues" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."event_pass_tiers" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "tier_name" character varying NOT NULL,
    "price_cents" integer NOT NULL,
    "requires_team" boolean DEFAULT true NOT NULL,
    "is_active" boolean DEFAULT true NOT NULL,
    "created_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "capacity" integer,
    "sold_count" integer DEFAULT 0 NOT NULL,
    "form_fields" "jsonb" NOT NULL,
    "team_size" integer NOT NULL,
    "player_fields" "jsonb" NOT NULL,
    "user_id" "uuid",
    "host_email" character varying DEFAULT 'contact@usync.gg'::character varying,
    "pool_id" "uuid"
);


ALTER TABLE "public"."event_pass_tiers" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."event_registrations" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "pass_tier_id" "uuid" NOT NULL,
    "user_id" "uuid",
    "team_name" character varying,
    "team_name_normalized" character varying,
    "contact_username" character varying,
    "contact_email" character varying NOT NULL,
    "player_info" "jsonb" NOT NULL,
    "price_snapshot_cents" integer NOT NULL,
    "fee_snapshot_cents" integer NOT NULL,
    "total_snapshot_cents" integer NOT NULL,
    "stripe_payment_intent_id" character varying,
    "payment_status" character varying DEFAULT 'pending'::character varying NOT NULL,
    "paid_at" timestamp with time zone,
    "receipt_email_sent_at" timestamp with time zone,
    "custom_fields" "jsonb" NOT NULL,
    "created_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "org_twitter" character varying,
    "host_confirmation_sent_at" timestamp with time zone
);


ALTER TABLE "public"."event_registrations" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."event_standings" (
    "event_id" "uuid" NOT NULL,
    "entry_id" "uuid" NOT NULL,
    "placement" smallint NOT NULL,
    "prize_cents" bigint,
    "recorded_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_event_standings_placement" CHECK (("placement" >= 1)),
    CONSTRAINT "ck_event_standings_prize" CHECK ((("prize_cents" IS NULL) OR ("prize_cents" >= 0)))
);


ALTER TABLE "public"."event_standings" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."events" (
    "id" "uuid" NOT NULL,
    "user_id" "uuid",
    "event_type" character varying NOT NULL
);


ALTER TABLE "public"."events" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."form_parent" (
    "id" "uuid" NOT NULL,
    "form_type" character varying NOT NULL
);


ALTER TABLE "public"."form_parent" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."game_modes" (
    "id" integer NOT NULL,
    "game_id" smallint NOT NULL,
    "key" character varying NOT NULL,
    "name" character varying NOT NULL
);


ALTER TABLE "public"."game_modes" OWNER TO "postgres";


ALTER TABLE "public"."game_modes" ALTER COLUMN "id" ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME "public"."game_modes_id_seq"
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);



CREATE TABLE IF NOT EXISTS "public"."game_title_modes" (
    "title_id" integer NOT NULL,
    "mode_id" integer NOT NULL
);


ALTER TABLE "public"."game_title_modes" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."game_titles" (
    "id" integer NOT NULL,
    "game_id" smallint NOT NULL,
    "key" character varying NOT NULL,
    "name" character varying NOT NULL,
    "release_year" smallint
);


ALTER TABLE "public"."game_titles" OWNER TO "postgres";


ALTER TABLE "public"."game_titles" ALTER COLUMN "id" ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME "public"."game_titles_id_seq"
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);



CREATE TABLE IF NOT EXISTS "public"."games" (
    "id" smallint NOT NULL,
    "key" character varying NOT NULL,
    "name" character varying NOT NULL,
    "sort_order" smallint DEFAULT '0'::smallint NOT NULL
);


ALTER TABLE "public"."games" OWNER TO "postgres";


CREATE SEQUENCE IF NOT EXISTS "public"."games_id_seq"
    AS smallint
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


ALTER SEQUENCE "public"."games_id_seq" OWNER TO "postgres";


ALTER SEQUENCE "public"."games_id_seq" OWNED BY "public"."games"."id";



CREATE TABLE IF NOT EXISTS "public"."general_form" (
    "id" "uuid" NOT NULL,
    "form_id" "uuid" NOT NULL,
    "team_name" character varying NOT NULL,
    "captain_username" character varying NOT NULL,
    "player_usernames" character varying[] NOT NULL,
    "player_socials" character varying[] NOT NULL,
    "team_email" character varying NOT NULL,
    "event_name" character varying NOT NULL,
    "games" character varying[] NOT NULL
);


ALTER TABLE "public"."general_form" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."hosts" (
    "games" character varying[],
    "other_games" character varying,
    "organization" character varying NOT NULL,
    "host_country" character varying NOT NULL,
    "event_types" character varying[],
    "profile_id" "uuid" NOT NULL
);


ALTER TABLE "public"."hosts" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."lan_events" (
    "event_id" "uuid" NOT NULL,
    "name" character varying NOT NULL,
    "date" character varying NOT NULL,
    "location" character varying NOT NULL,
    "details" character varying[] NOT NULL,
    "fee_details" character varying[] NOT NULL,
    "url" character varying NOT NULL,
    "header_img" character varying NOT NULL,
    "banner_img" character varying NOT NULL,
    "status" character varying NOT NULL,
    "verified" boolean NOT NULL,
    "archived" boolean NOT NULL,
    "game" character varying NOT NULL,
    "drop_val" boolean DEFAULT true NOT NULL,
    "path" character varying NOT NULL,
    "lat" double precision DEFAULT 0.0 NOT NULL,
    "long" double precision DEFAULT 0.0 NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "seo_title" character varying,
    "seo_description" character varying,
    "usync_pass" boolean DEFAULT false NOT NULL
);


ALTER TABLE "public"."lan_events" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."lan_statistics" (
    "id" "uuid" NOT NULL,
    "stat_id" "uuid" NOT NULL,
    "placing" character varying,
    "event_name" character varying,
    "proof" character varying,
    "status" character varying NOT NULL
);


ALTER TABLE "public"."lan_statistics" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."league_events" (
    "event_id" "uuid" NOT NULL,
    "name" character varying NOT NULL,
    "seasonality" character varying NOT NULL,
    "details" character varying[] NOT NULL,
    "region" character varying NOT NULL,
    "team_size" character varying NOT NULL,
    "fee_details" character varying[] NOT NULL,
    "url" character varying NOT NULL,
    "header_img" character varying NOT NULL,
    "banner_img" character varying NOT NULL,
    "status" character varying NOT NULL,
    "verified" boolean NOT NULL,
    "game" character varying NOT NULL,
    "drop_val" boolean DEFAULT true NOT NULL,
    "path" character varying NOT NULL,
    "group" character varying,
    "is_hs" boolean DEFAULT false NOT NULL,
    "is_college" boolean DEFAULT false NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "seo_title" character varying,
    "seo_description" character varying
);


ALTER TABLE "public"."league_events" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."league_parent_events" (
    "name" character varying NOT NULL,
    "banner_img" character varying NOT NULL,
    "status" character varying NOT NULL,
    "verified" boolean NOT NULL,
    "game" character varying NOT NULL,
    "path" character varying NOT NULL,
    "id" "uuid" NOT NULL,
    "drop_val" boolean DEFAULT true NOT NULL,
    "header_img" character varying DEFAULT 'pending'::character varying NOT NULL,
    "is_hs" boolean DEFAULT false NOT NULL,
    "is_college" boolean DEFAULT false NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "seo_title" character varying,
    "seo_description" character varying
);


ALTER TABLE "public"."league_parent_events" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."ledger_accounts" (
    "id" "uuid" DEFAULT "gen_random_uuid"() NOT NULL,
    "type" "text" NOT NULL,
    "wallet_id" "uuid",
    "balance_cents" bigint DEFAULT 0 NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "event_id" "uuid",
    CONSTRAINT "ck_ledger_accounts_owner" CHECK (((("type" = ANY (ARRAY['wallet_deposited'::"text", 'wallet_earnings'::"text", 'wallet_pending_withdrawal'::"text"])) = ("wallet_id" IS NOT NULL)) AND (("type" = ANY (ARRAY['event_pool'::"text", 'event_guarantee'::"text"])) = ("event_id" IS NOT NULL)))),
    CONSTRAINT "ck_ledger_accounts_type" CHECK (("type" = ANY (ARRAY['wallet_deposited'::"text", 'wallet_earnings'::"text", 'platform_revenue'::"text", 'external'::"text", 'event_pool'::"text", 'event_guarantee'::"text", 'wallet_pending_withdrawal'::"text"])))
);


ALTER TABLE "public"."ledger_accounts" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."ledger_lines" (
    "id" bigint NOT NULL,
    "transaction_id" "uuid" NOT NULL,
    "ledger_account_id" "uuid" NOT NULL,
    "amount_cents" bigint NOT NULL,
    CONSTRAINT "ck_ledger_lines_nonzero" CHECK (("amount_cents" <> 0))
);


ALTER TABLE "public"."ledger_lines" OWNER TO "postgres";


ALTER TABLE "public"."ledger_lines" ALTER COLUMN "id" ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME "public"."ledger_lines_id_seq"
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);



CREATE TABLE IF NOT EXISTS "public"."ledger_transactions" (
    "id" "uuid" DEFAULT "gen_random_uuid"() NOT NULL,
    "kind" "text" NOT NULL,
    "deposit_id" "uuid",
    "created_by_account_id" "uuid",
    "reason" "text",
    "reference" "text",
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "idempotency_key" "text",
    "entry_payment_id" "uuid",
    "event_id" "uuid",
    "withdrawal_id" "uuid",
    CONSTRAINT "ck_ledger_transactions_entry_payment" CHECK ((("kind" = ANY (ARRAY['entry_fee'::"text", 'entry_refund'::"text"])) = ("entry_payment_id" IS NOT NULL))),
    CONSTRAINT "ck_ledger_transactions_event" CHECK ((("kind" <> ALL (ARRAY['entry_fee'::"text", 'entry_refund'::"text", 'guarantee_fund'::"text", 'guarantee_refund'::"text", 'event_payout'::"text"])) OR ("event_id" IS NOT NULL))),
    CONSTRAINT "ck_ledger_transactions_kind" CHECK (("kind" = ANY (ARRAY['deposit'::"text", 'deposit_refund'::"text", 'chargeback'::"text", 'chargeback_reversal'::"text", 'manual_credit'::"text", 'manual_debit'::"text", 'deposit_refund_reversal'::"text", 'entry_fee'::"text", 'entry_refund'::"text", 'guarantee_fund'::"text", 'guarantee_refund'::"text", 'event_payout'::"text", 'withdrawal_request'::"text", 'withdrawal_complete'::"text", 'withdrawal_return'::"text"]))),
    CONSTRAINT "ck_ledger_transactions_manual_reason" CHECK ((("kind" <> ALL (ARRAY['manual_credit'::"text", 'manual_debit'::"text"])) OR (("reason" IS NOT NULL) AND ("reference" IS NOT NULL)))),
    CONSTRAINT "ck_ledger_transactions_withdrawal" CHECK ((("kind" = ANY (ARRAY['withdrawal_request'::"text", 'withdrawal_complete'::"text", 'withdrawal_return'::"text"])) = ("withdrawal_id" IS NOT NULL)))
);


ALTER TABLE "public"."ledger_transactions" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."match_chats" (
    "chat_id" "uuid" NOT NULL,
    "match_id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL
);


ALTER TABLE "public"."match_chats" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."match_decisions" (
    "id" "uuid" NOT NULL,
    "match_id" "uuid" NOT NULL,
    "decided_by_profile_id" "uuid",
    "action" character varying NOT NULL,
    "issue_id" "uuid",
    "reverts_decision_id" "uuid",
    "prev_status" character varying NOT NULL,
    "prev_score_a" smallint,
    "prev_score_b" smallint,
    "prev_winner_entry_id" "uuid",
    "new_status" character varying NOT NULL,
    "new_score_a" smallint,
    "new_score_b" smallint,
    "new_winner_entry_id" "uuid",
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_match_decisions_action" CHECK ((("action")::"text" = ANY ((ARRAY['award'::character varying, 'forfeit'::character varying, 'clear'::character varying, 'uphold'::character varying, 'revert'::character varying])::"text"[])))
);


ALTER TABLE "public"."match_decisions" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."match_reports" (
    "id" "uuid" NOT NULL,
    "match_id" "uuid" NOT NULL,
    "entry_id" "uuid" NOT NULL,
    "reported_by_profile_id" "uuid",
    "score_a" smallint NOT NULL,
    "score_b" smallint NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_match_reports_scores" CHECK ((("score_a" >= 0) AND ("score_b" >= 0) AND ("score_a" <> "score_b")))
);


ALTER TABLE "public"."match_reports" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."notifications" (
    "id" "uuid" NOT NULL,
    "account_id" "uuid" NOT NULL,
    "type" character varying NOT NULL,
    "data" "jsonb" DEFAULT '{}'::"jsonb" NOT NULL,
    "read" boolean DEFAULT false NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "read_at" timestamp with time zone
);


ALTER TABLE "public"."notifications" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."organizations" (
    "profile_id" "uuid" NOT NULL,
    "organization" character varying NOT NULL,
    "org_country" character varying NOT NULL,
    "games" character varying[],
    "other_games" character varying,
    "verified" boolean DEFAULT false NOT NULL,
    "website" character varying,
    "contact_email" character varying
);


ALTER TABLE "public"."organizations" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."pass_pools" (
    "id" "uuid" NOT NULL,
    "event_id" "uuid" NOT NULL,
    "name" character varying NOT NULL,
    "capacity" integer NOT NULL,
    "sold_count" integer DEFAULT 0 NOT NULL,
    "created_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_pass_pools_capacity_positive" CHECK (("capacity" > 0)),
    CONSTRAINT "ck_pass_pools_sold_count_nonnegative" CHECK (("sold_count" >= 0))
);


ALTER TABLE "public"."pass_pools" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."player_comp_site_accounts" (
    "id" "uuid" NOT NULL,
    "player_id" "uuid" NOT NULL,
    "site_id" "uuid" NOT NULL,
    "username" character varying NOT NULL
);


ALTER TABLE "public"."player_comp_site_accounts" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."players" (
    "battlenet" character varying,
    "activision" character varying,
    "steam" character varying,
    "riot" character varying,
    "games" character varying[],
    "first_name" character varying NOT NULL,
    "last_name" character varying NOT NULL,
    "phone_number" character varying,
    "gender" character varying,
    "date_of_birth" "date",
    "country" character varying,
    "other_games" character varying,
    "profile_id" "uuid" NOT NULL
);


ALTER TABLE "public"."players" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."profile_links" (
    "profile_id" "uuid" NOT NULL,
    "account_id" "uuid" NOT NULL,
    "platform" "public"."link_platform" NOT NULL,
    "handle" character varying NOT NULL,
    "canonical_handle" character varying NOT NULL
);


ALTER TABLE "public"."profile_links" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."profiles" (
    "id" "uuid" NOT NULL,
    "public_id" character varying NOT NULL,
    "account_id" "uuid" NOT NULL,
    "type" "public"."profile_type" NOT NULL,
    "username" character varying NOT NULL,
    "canonical_username" character varying NOT NULL,
    "bio" character varying,
    "profile_picture" character varying,
    "bracket_hosting" boolean DEFAULT true NOT NULL,
    "other_roles" character varying[],
    "other_role_detail" character varying,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL
);


ALTER TABLE "public"."profiles" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."rulesets" (
    "id" integer NOT NULL,
    "game_id" smallint NOT NULL,
    "game_title_id" integer,
    "key" character varying NOT NULL,
    "name" character varying NOT NULL,
    "url" character varying NOT NULL,
    "sort_order" smallint DEFAULT '0'::smallint NOT NULL
);


ALTER TABLE "public"."rulesets" OWNER TO "postgres";


CREATE SEQUENCE IF NOT EXISTS "public"."rulesets_id_seq"
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


ALTER SEQUENCE "public"."rulesets_id_seq" OWNER TO "postgres";


ALTER SEQUENCE "public"."rulesets_id_seq" OWNED BY "public"."rulesets"."id";



CREATE TABLE IF NOT EXISTS "public"."site_statistics" (
    "id" "uuid" NOT NULL,
    "stat_id" "uuid" NOT NULL,
    "earnings" character varying,
    "wins" character varying,
    "losses" character varying,
    "status" character varying NOT NULL,
    "site_url" character varying
);


ALTER TABLE "public"."site_statistics" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."statistics" (
    "id" "uuid" NOT NULL,
    "user_id" "uuid" NOT NULL,
    "stat_type" character varying NOT NULL
);


ALTER TABLE "public"."statistics" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."team_games" (
    "team_id" "uuid" NOT NULL,
    "game_id" smallint NOT NULL
);


ALTER TABLE "public"."team_games" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."team_invites" (
    "id" "uuid" NOT NULL,
    "team_id" "uuid" NOT NULL,
    "profile_id" "uuid" NOT NULL,
    "status" character varying DEFAULT 'pending'::character varying NOT NULL,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "invited_by_profile_id" "uuid",
    "responded_at" timestamp with time zone,
    CONSTRAINT "ck_team_invites_status" CHECK ((("status")::"text" = ANY ((ARRAY['pending'::character varying, 'accepted'::character varying, 'declined'::character varying, 'cancelled'::character varying])::"text"[])))
);


ALTER TABLE "public"."team_invites" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."team_members" (
    "team_id" "uuid" NOT NULL,
    "profile_id" "uuid" NOT NULL,
    "role" character varying DEFAULT 'player'::character varying NOT NULL,
    "joined_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    CONSTRAINT "ck_team_members_role" CHECK ((("role")::"text" = ANY ((ARRAY['captain'::character varying, 'player'::character varying])::"text"[])))
);


ALTER TABLE "public"."team_members" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."teams" (
    "id" "uuid" NOT NULL,
    "public_id" character varying NOT NULL,
    "owner_profile_id" "uuid" NOT NULL,
    "name" character varying NOT NULL,
    "canonical_name" character varying NOT NULL,
    "picture" character varying,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL
);


ALTER TABLE "public"."teams" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."tournament_statistics" (
    "id" "uuid" NOT NULL,
    "stat_id" "uuid" NOT NULL,
    "site_url" character varying,
    "elites" integer,
    "golds" integer,
    "silvers" integer,
    "bronzes" integer,
    "status" character varying NOT NULL
);


ALTER TABLE "public"."tournament_statistics" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."tournaments_parent" (
    "id" "uuid" NOT NULL,
    "game" character varying NOT NULL
);


ALTER TABLE "public"."tournaments_parent" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."users" (
    "id" "uuid" NOT NULL,
    "email" character varying NOT NULL,
    "verified" boolean DEFAULT false NOT NULL,
    "default_profile_id" "uuid",
    "tos_version" character varying(32),
    "tos_accepted_at" timestamp with time zone
);


ALTER TABLE "public"."users" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."venues" (
    "venue_name" character varying NOT NULL,
    "location" character varying NOT NULL,
    "profile_id" "uuid" NOT NULL
);


ALTER TABLE "public"."venues" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."wager_events" (
    "event_id" "uuid" NOT NULL,
    "name" character varying NOT NULL,
    "details" character varying[] NOT NULL,
    "restrictions" "jsonb" NOT NULL,
    "url" character varying NOT NULL,
    "header_img" character varying NOT NULL,
    "banner_img" character varying NOT NULL,
    "status" character varying NOT NULL,
    "availability" character varying[] NOT NULL,
    "verified" boolean NOT NULL,
    "game" character varying NOT NULL,
    "drop_val" boolean DEFAULT true NOT NULL,
    "fee_details" character varying[] NOT NULL,
    "path" character varying NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "seo_title" character varying,
    "seo_description" character varying
);


ALTER TABLE "public"."wager_events" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."wallets" (
    "id" "uuid" DEFAULT "gen_random_uuid"() NOT NULL,
    "account_id" "uuid",
    "frozen_at" timestamp with time zone,
    "created_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "auto_pay_until" timestamp with time zone
);


ALTER TABLE "public"."wallets" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."withdrawals" (
    "id" "uuid" DEFAULT "gen_random_uuid"() NOT NULL,
    "wallet_id" "uuid" NOT NULL,
    "amount_cents" bigint NOT NULL,
    "status" "text" DEFAULT 'pending'::"text" NOT NULL,
    "requested_by_account_id" "uuid",
    "requested_at" timestamp with time zone DEFAULT "now"() NOT NULL,
    "decided_by_account_id" "uuid",
    "decided_at" timestamp with time zone,
    "return_reason" "text",
    "external_reference" "text",
    "idempotency_key" "text" NOT NULL,
    CONSTRAINT "ck_withdrawals_amount" CHECK (("amount_cents" > 0)),
    CONSTRAINT "ck_withdrawals_decided_at" CHECK ((("status" = 'pending'::"text") = ("decided_at" IS NULL))),
    CONSTRAINT "ck_withdrawals_external_reference" CHECK ((("status" = 'completed'::"text") OR ("external_reference" IS NULL))),
    CONSTRAINT "ck_withdrawals_return_reason" CHECK ((("status" = 'returned'::"text") = ("return_reason" IS NOT NULL))),
    CONSTRAINT "ck_withdrawals_status" CHECK (("status" = ANY (ARRAY['pending'::"text", 'completed'::"text", 'returned'::"text"])))
);


ALTER TABLE "public"."withdrawals" OWNER TO "postgres";


CREATE TABLE IF NOT EXISTS "public"."xp_events" (
    "event_id" "uuid" NOT NULL,
    "name" character varying NOT NULL,
    "details" character varying[] NOT NULL,
    "restrictions" "jsonb" NOT NULL,
    "url" character varying NOT NULL,
    "header_img" character varying NOT NULL,
    "banner_img" character varying NOT NULL,
    "status" character varying NOT NULL,
    "verified" boolean NOT NULL,
    "game" character varying NOT NULL,
    "drop_val" boolean DEFAULT true NOT NULL,
    "availability" character varying[] NOT NULL,
    "path" character varying NOT NULL,
    "updated_at" timestamp without time zone DEFAULT "now"() NOT NULL,
    "fee_details" character varying[] DEFAULT '{}'::character varying[] NOT NULL,
    "seo_title" character varying,
    "seo_description" character varying
);


ALTER TABLE "public"."xp_events" OWNER TO "postgres";


ALTER TABLE ONLY "public"."games" ALTER COLUMN "id" SET DEFAULT "nextval"('"public"."games_id_seq"'::"regclass");



ALTER TABLE ONLY "public"."rulesets" ALTER COLUMN "id" SET DEFAULT "nextval"('"public"."rulesets_id_seq"'::"regclass");



ALTER TABLE ONLY "public"."admin_audit_log"
    ADD CONSTRAINT "admin_audit_log_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."admins"
    ADD CONSTRAINT "admins_pkey" PRIMARY KEY ("user_id");



-- alembic_version primary key omitted: Alembic creates it before this runs.



ALTER TABLE ONLY "public"."bracket_entries"
    ADD CONSTRAINT "bracket_entries_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."bracket_entry_players"
    ADD CONSTRAINT "bracket_entry_players_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."bracket_event_admins"
    ADD CONSTRAINT "bracket_event_admins_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "bracket_events_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."bracket_formats"
    ADD CONSTRAINT "bracket_formats_pkey" PRIMARY KEY ("key");



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "bracket_matches_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."bracket_seeds"
    ADD CONSTRAINT "bracket_seeds_pkey" PRIMARY KEY ("bracket_id", "entry_id");



ALTER TABLE ONLY "public"."brackets"
    ADD CONSTRAINT "brackets_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."chat_members"
    ADD CONSTRAINT "chat_members_pkey" PRIMARY KEY ("chat_id", "profile_id");



ALTER TABLE ONLY "public"."chat_messages"
    ADD CONSTRAINT "chat_messages_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."chats"
    ADD CONSTRAINT "chats_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."cod_tournaments"
    ADD CONSTRAINT "cod_tournaments_site_id_key" UNIQUE ("site_id");



ALTER TABLE ONLY "public"."competitive_site_games"
    ADD CONSTRAINT "competitive_site_games_pkey" PRIMARY KEY ("id", "game");



ALTER TABLE ONLY "public"."competitive_sites"
    ADD CONSTRAINT "competitive_sites_id_key" UNIQUE ("id");



ALTER TABLE ONLY "public"."competitive_sites"
    ADD CONSTRAINT "competitive_sites_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."deposits"
    ADD CONSTRAINT "deposits_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."entry_payments"
    ADD CONSTRAINT "entry_payments_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."event_claims"
    ADD CONSTRAINT "event_claims_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."event_issue_actions"
    ADD CONSTRAINT "event_issue_actions_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."event_issues"
    ADD CONSTRAINT "event_issues_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."event_pass_tiers"
    ADD CONSTRAINT "event_pass_tiers_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."event_registrations"
    ADD CONSTRAINT "event_registrations_id_key" UNIQUE ("id");



ALTER TABLE ONLY "public"."event_registrations"
    ADD CONSTRAINT "event_registrations_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."event_registrations"
    ADD CONSTRAINT "event_registrations_stripe_payment_intent_id_key" UNIQUE ("stripe_payment_intent_id");



ALTER TABLE ONLY "public"."event_standings"
    ADD CONSTRAINT "event_standings_pkey" PRIMARY KEY ("event_id", "entry_id");



ALTER TABLE ONLY "public"."events"
    ADD CONSTRAINT "events_id_key" UNIQUE ("id");



ALTER TABLE ONLY "public"."events"
    ADD CONSTRAINT "events_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."profile_links"
    ADD CONSTRAINT "ex_profile_links_claimed" EXCLUDE USING "gist" ("platform" WITH =, "canonical_handle" WITH =, "account_id" WITH <>);



ALTER TABLE ONLY "public"."form_parent"
    ADD CONSTRAINT "form_parent_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."game_modes"
    ADD CONSTRAINT "game_modes_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."game_title_modes"
    ADD CONSTRAINT "game_title_modes_pkey" PRIMARY KEY ("title_id", "mode_id");



ALTER TABLE ONLY "public"."game_titles"
    ADD CONSTRAINT "game_titles_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."games"
    ADD CONSTRAINT "games_key_key" UNIQUE ("key");



ALTER TABLE ONLY "public"."games"
    ADD CONSTRAINT "games_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."general_form"
    ADD CONSTRAINT "general_form_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."hosts"
    ADD CONSTRAINT "hosts_pkey" PRIMARY KEY ("profile_id");



ALTER TABLE ONLY "public"."lan_events"
    ADD CONSTRAINT "lan_events_event_id_key" UNIQUE ("event_id");



ALTER TABLE ONLY "public"."lan_events"
    ADD CONSTRAINT "lan_events_path_key" UNIQUE ("path");



ALTER TABLE ONLY "public"."lan_statistics"
    ADD CONSTRAINT "lan_statistics_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."league_events"
    ADD CONSTRAINT "league_events_event_id_key" UNIQUE ("event_id");



ALTER TABLE ONLY "public"."league_parent_events"
    ADD CONSTRAINT "league_parent_events_id_key" UNIQUE ("id");



ALTER TABLE ONLY "public"."league_parent_events"
    ADD CONSTRAINT "league_parent_events_name_key" UNIQUE ("name");



ALTER TABLE ONLY "public"."ledger_accounts"
    ADD CONSTRAINT "ledger_accounts_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."ledger_lines"
    ADD CONSTRAINT "ledger_lines_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."ledger_transactions"
    ADD CONSTRAINT "ledger_transactions_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."match_chats"
    ADD CONSTRAINT "match_chats_match_id_key" UNIQUE ("match_id");



ALTER TABLE ONLY "public"."match_chats"
    ADD CONSTRAINT "match_chats_pkey" PRIMARY KEY ("chat_id");



ALTER TABLE ONLY "public"."match_decisions"
    ADD CONSTRAINT "match_decisions_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."match_reports"
    ADD CONSTRAINT "match_reports_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."notifications"
    ADD CONSTRAINT "notifications_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."organizations"
    ADD CONSTRAINT "organizations_pkey" PRIMARY KEY ("profile_id");



ALTER TABLE ONLY "public"."pass_pools"
    ADD CONSTRAINT "pass_pools_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."player_comp_site_accounts"
    ADD CONSTRAINT "player_comp_site_accounts_id_key" UNIQUE ("id");



ALTER TABLE ONLY "public"."player_comp_site_accounts"
    ADD CONSTRAINT "player_comp_site_accounts_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."players"
    ADD CONSTRAINT "players_activision_key" UNIQUE ("activision");



ALTER TABLE ONLY "public"."players"
    ADD CONSTRAINT "players_battlenet_key" UNIQUE ("battlenet");



ALTER TABLE ONLY "public"."players"
    ADD CONSTRAINT "players_pkey" PRIMARY KEY ("profile_id");



ALTER TABLE ONLY "public"."players"
    ADD CONSTRAINT "players_riot_key" UNIQUE ("riot");



ALTER TABLE ONLY "public"."players"
    ADD CONSTRAINT "players_steam_key" UNIQUE ("steam");



ALTER TABLE ONLY "public"."profile_links"
    ADD CONSTRAINT "profile_links_pkey" PRIMARY KEY ("profile_id", "platform");



ALTER TABLE ONLY "public"."profiles"
    ADD CONSTRAINT "profiles_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."rulesets"
    ADD CONSTRAINT "rulesets_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."site_statistics"
    ADD CONSTRAINT "site_statistics_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."statistics"
    ADD CONSTRAINT "statistics_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."team_games"
    ADD CONSTRAINT "team_games_pkey" PRIMARY KEY ("team_id", "game_id");



ALTER TABLE ONLY "public"."team_invites"
    ADD CONSTRAINT "team_invites_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."team_members"
    ADD CONSTRAINT "team_members_pkey" PRIMARY KEY ("team_id", "profile_id");



ALTER TABLE ONLY "public"."teams"
    ADD CONSTRAINT "teams_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."tournament_statistics"
    ADD CONSTRAINT "tournament_statistics_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."tournaments_parent"
    ADD CONSTRAINT "tournaments_parent_id_key" UNIQUE ("id");



ALTER TABLE ONLY "public"."tournaments_parent"
    ADD CONSTRAINT "tournaments_parent_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."bracket_entry_players"
    ADD CONSTRAINT "uq_bracket_entry_players_event_profile" UNIQUE ("event_id", "profile_id");



ALTER TABLE ONLY "public"."bracket_event_admins"
    ADD CONSTRAINT "uq_bracket_event_admins" UNIQUE ("event_id", "profile_id");



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "uq_bracket_events_public_id" UNIQUE ("public_id");



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "uq_bracket_matches_bracket_code" UNIQUE ("bracket_id", "code");



ALTER TABLE ONLY "public"."bracket_seeds"
    ADD CONSTRAINT "uq_bracket_seeds_bracket_seed" UNIQUE ("bracket_id", "seed");



ALTER TABLE ONLY "public"."brackets"
    ADD CONSTRAINT "uq_brackets_event_id" UNIQUE ("event_id");



ALTER TABLE ONLY "public"."deposits"
    ADD CONSTRAINT "uq_deposits_idempotency_key" UNIQUE ("idempotency_key");



ALTER TABLE ONLY "public"."deposits"
    ADD CONSTRAINT "uq_deposits_payment_intent" UNIQUE ("stripe_payment_intent_id");



ALTER TABLE ONLY "public"."event_pass_tiers"
    ADD CONSTRAINT "uq_event_pass_tiers_event_tier_name" UNIQUE ("event_id", "tier_name");



ALTER TABLE ONLY "public"."game_modes"
    ADD CONSTRAINT "uq_game_modes_game_key" UNIQUE ("game_id", "key");



ALTER TABLE ONLY "public"."game_titles"
    ADD CONSTRAINT "uq_game_titles_game_key" UNIQUE ("game_id", "key");



ALTER TABLE ONLY "public"."league_events"
    ADD CONSTRAINT "uq_league_events_game_path" UNIQUE ("game", "path");



ALTER TABLE ONLY "public"."league_parent_events"
    ADD CONSTRAINT "uq_league_parent_events_game_path" UNIQUE ("game", "path");



ALTER TABLE ONLY "public"."match_reports"
    ADD CONSTRAINT "uq_match_reports_match_entry" UNIQUE ("match_id", "entry_id");



ALTER TABLE ONLY "public"."player_comp_site_accounts"
    ADD CONSTRAINT "uq_player_id_comp_site_id" UNIQUE ("player_id", "site_id");



ALTER TABLE ONLY "public"."profiles"
    ADD CONSTRAINT "uq_profiles_account_id_id" UNIQUE ("account_id", "id");



ALTER TABLE ONLY "public"."profiles"
    ADD CONSTRAINT "uq_profiles_account_type" UNIQUE ("account_id", "type");



ALTER TABLE ONLY "public"."profiles"
    ADD CONSTRAINT "uq_profiles_public_id" UNIQUE ("public_id");



ALTER TABLE ONLY "public"."profiles"
    ADD CONSTRAINT "uq_profiles_type_canonical_username" UNIQUE ("type", "canonical_username");



ALTER TABLE ONLY "public"."rulesets"
    ADD CONSTRAINT "uq_rulesets_game_key" UNIQUE ("game_id", "key");



ALTER TABLE ONLY "public"."teams"
    ADD CONSTRAINT "uq_teams_owner_canonical_name" UNIQUE ("owner_profile_id", "canonical_name");



ALTER TABLE ONLY "public"."teams"
    ADD CONSTRAINT "uq_teams_public_id" UNIQUE ("public_id");



ALTER TABLE ONLY "public"."wager_events"
    ADD CONSTRAINT "uq_wager_events_game_path" UNIQUE ("game", "path");



ALTER TABLE ONLY "public"."wallets"
    ADD CONSTRAINT "uq_wallets_account" UNIQUE ("account_id");



ALTER TABLE ONLY "public"."withdrawals"
    ADD CONSTRAINT "uq_withdrawals_idempotency_key" UNIQUE ("idempotency_key");



ALTER TABLE ONLY "public"."xp_events"
    ADD CONSTRAINT "uq_xp_events_game_path" UNIQUE ("game", "path");



ALTER TABLE ONLY "public"."users"
    ADD CONSTRAINT "users_id_key" UNIQUE ("id");



ALTER TABLE ONLY "public"."users"
    ADD CONSTRAINT "users_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."venues"
    ADD CONSTRAINT "venues_pkey" PRIMARY KEY ("profile_id", "venue_name");



ALTER TABLE ONLY "public"."wager_events"
    ADD CONSTRAINT "wager_events_event_id_key" UNIQUE ("event_id");



ALTER TABLE ONLY "public"."wallets"
    ADD CONSTRAINT "wallets_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."withdrawals"
    ADD CONSTRAINT "withdrawals_pkey" PRIMARY KEY ("id");



ALTER TABLE ONLY "public"."xp_events"
    ADD CONSTRAINT "xp_events_event_id_key" UNIQUE ("event_id");



CREATE INDEX "ix_bracket_entries_event_id" ON "public"."bracket_entries" USING "btree" ("event_id");



CREATE INDEX "ix_bracket_entries_profile_id" ON "public"."bracket_entries" USING "btree" ("profile_id");



CREATE INDEX "ix_bracket_entries_team_id" ON "public"."bracket_entries" USING "btree" ("team_id");



CREATE INDEX "ix_bracket_entry_players_entry_id" ON "public"."bracket_entry_players" USING "btree" ("entry_id");



CREATE INDEX "ix_bracket_entry_players_profile_id" ON "public"."bracket_entry_players" USING "btree" ("profile_id");



CREATE INDEX "ix_bracket_event_admins_event_id" ON "public"."bracket_event_admins" USING "btree" ("event_id");



CREATE INDEX "ix_bracket_event_admins_profile_id" ON "public"."bracket_event_admins" USING "btree" ("profile_id");



CREATE INDEX "ix_bracket_events_game_id" ON "public"."bracket_events" USING "btree" ("game_id");



CREATE INDEX "ix_bracket_events_host_profile_id" ON "public"."bracket_events" USING "btree" ("host_profile_id");



CREATE INDEX "ix_bracket_events_payout_due" ON "public"."bracket_events" USING "btree" ("payout_due_at") WHERE (("payout_due_at" IS NOT NULL) AND ("paid_out_at" IS NULL));



CREATE INDEX "ix_bracket_matches_bracket_id" ON "public"."bracket_matches" USING "btree" ("bracket_id");



CREATE INDEX "ix_bracket_matches_entry_a_id" ON "public"."bracket_matches" USING "btree" ("entry_a_id");



CREATE INDEX "ix_bracket_matches_entry_b_id" ON "public"."bracket_matches" USING "btree" ("entry_b_id");



CREATE INDEX "ix_chat_members_account" ON "public"."chat_members" USING "btree" ("account_id");



CREATE INDEX "ix_chat_messages_chat" ON "public"."chat_messages" USING "btree" ("chat_id", "id");



CREATE INDEX "ix_chats_open" ON "public"."chats" USING "btree" ("closes_at") WHERE ("closed_at" IS NULL);



CREATE INDEX "ix_deposits_wallet_created" ON "public"."deposits" USING "btree" ("wallet_id", "created_at");



CREATE INDEX "ix_entry_payments_entry" ON "public"."entry_payments" USING "btree" ("entry_id");



CREATE INDEX "ix_entry_payments_event_status" ON "public"."entry_payments" USING "btree" ("event_id", "status");



CREATE INDEX "ix_entry_payments_payer" ON "public"."entry_payments" USING "btree" ("payer_wallet_id");



CREATE INDEX "ix_event_claims_account_id" ON "public"."event_claims" USING "btree" ("account_id");



CREATE INDEX "ix_event_claims_event_id" ON "public"."event_claims" USING "btree" ("event_id");



CREATE INDEX "ix_event_issue_actions_issue_id" ON "public"."event_issue_actions" USING "btree" ("issue_id");



CREATE INDEX "ix_event_issues_match_id" ON "public"."event_issues" USING "btree" ("match_id");



CREATE INDEX "ix_event_issues_queue" ON "public"."event_issues" USING "btree" ("event_id", "status", "created_at");



CREATE INDEX "ix_event_pass_tiers_pool_id" ON "public"."event_pass_tiers" USING "btree" ("pool_id");



CREATE INDEX "ix_event_pass_tiers_user_id" ON "public"."event_pass_tiers" USING "btree" ("user_id");



CREATE INDEX "ix_event_registrations_user_id" ON "public"."event_registrations" USING "btree" ("user_id");



CREATE INDEX "ix_event_standings_entry" ON "public"."event_standings" USING "btree" ("entry_id");



CREATE INDEX "ix_event_standings_event_placement" ON "public"."event_standings" USING "btree" ("event_id", "placement");



CREATE INDEX "ix_events_user_id" ON "public"."events" USING "btree" ("user_id");



CREATE INDEX "ix_game_modes_game_id" ON "public"."game_modes" USING "btree" ("game_id");



CREATE INDEX "ix_game_title_modes_mode_id" ON "public"."game_title_modes" USING "btree" ("mode_id");



CREATE INDEX "ix_game_titles_game_id" ON "public"."game_titles" USING "btree" ("game_id");



CREATE INDEX "ix_lan_statistics_stat_id" ON "public"."lan_statistics" USING "btree" ("stat_id");



CREATE INDEX "ix_ledger_lines_account" ON "public"."ledger_lines" USING "btree" ("ledger_account_id", "id");



CREATE INDEX "ix_ledger_lines_transaction" ON "public"."ledger_lines" USING "btree" ("transaction_id");



CREATE INDEX "ix_ledger_transactions_event" ON "public"."ledger_transactions" USING "btree" ("event_id") WHERE ("event_id" IS NOT NULL);



CREATE INDEX "ix_match_chats_event_id" ON "public"."match_chats" USING "btree" ("event_id");



CREATE INDEX "ix_match_decisions_match_id" ON "public"."match_decisions" USING "btree" ("match_id");



CREATE INDEX "ix_notifications_account_created" ON "public"."notifications" USING "btree" ("account_id", "created_at");



CREATE INDEX "ix_pass_pools_event_id" ON "public"."pass_pools" USING "btree" ("event_id");



CREATE INDEX "ix_rulesets_game_id" ON "public"."rulesets" USING "btree" ("game_id");



CREATE INDEX "ix_site_statistics_stat_id" ON "public"."site_statistics" USING "btree" ("stat_id");



CREATE INDEX "ix_statistics_user_id" ON "public"."statistics" USING "btree" ("user_id");



CREATE INDEX "ix_team_games_game_id" ON "public"."team_games" USING "btree" ("game_id");



CREATE INDEX "ix_team_invites_profile_id" ON "public"."team_invites" USING "btree" ("profile_id");



CREATE INDEX "ix_team_invites_team_id" ON "public"."team_invites" USING "btree" ("team_id");



CREATE INDEX "ix_team_members_profile_id" ON "public"."team_members" USING "btree" ("profile_id");



CREATE INDEX "ix_teams_owner_profile_id" ON "public"."teams" USING "btree" ("owner_profile_id");



CREATE INDEX "ix_tournament_statistics_stat_id" ON "public"."tournament_statistics" USING "btree" ("stat_id");



CREATE INDEX "ix_withdrawals_status_requested" ON "public"."withdrawals" USING "btree" ("status", "requested_at");



CREATE UNIQUE INDEX "uq_entry_payments_player_paid" ON "public"."entry_payments" USING "btree" ("event_id", "profile_id") WHERE (("status" = 'paid'::"text") AND ("covers" = 'player'::"text"));



CREATE UNIQUE INDEX "uq_entry_payments_team_paid" ON "public"."entry_payments" USING "btree" ("entry_id") WHERE (("status" = 'paid'::"text") AND ("covers" = 'team'::"text"));



CREATE UNIQUE INDEX "uq_event_claims_pending" ON "public"."event_claims" USING "btree" ("event_id", "account_id") WHERE (("status")::"text" = 'pending'::"text");



CREATE UNIQUE INDEX "uq_event_issues_one_dispute_per_side" ON "public"."event_issues" USING "btree" ("match_id", "raised_by_entry_id") WHERE (("type")::"text" = 'post_advancement_dispute'::"text");



CREATE UNIQUE INDEX "uq_event_issues_open_per_match_type" ON "public"."event_issues" USING "btree" ("match_id", "type") WHERE ((("status")::"text" = ANY ((ARRAY['open'::character varying, 'claimed'::character varying])::"text"[])) AND (("type")::"text" <> 'post_advancement_dispute'::"text"));



CREATE UNIQUE INDEX "uq_ledger_accounts_event_type" ON "public"."ledger_accounts" USING "btree" ("event_id", "type") WHERE ("event_id" IS NOT NULL);



CREATE UNIQUE INDEX "uq_ledger_accounts_system_type" ON "public"."ledger_accounts" USING "btree" ("type") WHERE ("type" = ANY (ARRAY['platform_revenue'::"text", 'external'::"text"]));



CREATE UNIQUE INDEX "uq_ledger_accounts_wallet_type" ON "public"."ledger_accounts" USING "btree" ("wallet_id", "type") WHERE ("wallet_id" IS NOT NULL);



CREATE UNIQUE INDEX "uq_ledger_transactions_deposit_kind" ON "public"."ledger_transactions" USING "btree" ("deposit_id", "kind") WHERE ("deposit_id" IS NOT NULL);



CREATE UNIQUE INDEX "uq_ledger_transactions_entry_payment_kind" ON "public"."ledger_transactions" USING "btree" ("entry_payment_id", "kind") WHERE ("entry_payment_id" IS NOT NULL);



CREATE UNIQUE INDEX "uq_ledger_transactions_event_once" ON "public"."ledger_transactions" USING "btree" ("event_id", "kind") WHERE ("kind" = ANY (ARRAY['guarantee_fund'::"text", 'guarantee_refund'::"text", 'event_payout'::"text"]));



CREATE UNIQUE INDEX "uq_ledger_transactions_idempotency_key" ON "public"."ledger_transactions" USING "btree" ("idempotency_key") WHERE ("idempotency_key" IS NOT NULL);



CREATE UNIQUE INDEX "uq_ledger_transactions_withdrawal_kind" ON "public"."ledger_transactions" USING "btree" ("withdrawal_id", "kind") WHERE ("withdrawal_id" IS NOT NULL);



CREATE UNIQUE INDEX "uq_registrations_event_team_name" ON "public"."event_registrations" USING "btree" ("event_id", "team_name_normalized") WHERE (("team_name_normalized" IS NOT NULL) AND (("payment_status")::"text" <> ALL ((ARRAY['expired'::character varying, 'canceled'::character varying, 'refunded'::character varying])::"text"[])));



CREATE UNIQUE INDEX "uq_registrations_individual_contact" ON "public"."event_registrations" USING "btree" ("event_id", "pass_tier_id", "contact_email") WHERE (("team_name_normalized" IS NULL) AND (("payment_status")::"text" <> ALL ((ARRAY['expired'::character varying, 'canceled'::character varying, 'refunded'::character varying])::"text"[])));



CREATE UNIQUE INDEX "uq_team_invites_pending" ON "public"."team_invites" USING "btree" ("team_id", "profile_id") WHERE (("status")::"text" = 'pending'::"text");



CREATE UNIQUE INDEX "uq_withdrawals_one_pending" ON "public"."withdrawals" USING "btree" ("wallet_id") WHERE ("status" = 'pending'::"text");



CREATE OR REPLACE TRIGGER "chat_messages_no_update" BEFORE UPDATE ON "public"."chat_messages" FOR EACH ROW EXECUTE FUNCTION "public"."chat_messages_no_update"();



CREATE OR REPLACE TRIGGER "ledger_accounts_guard" BEFORE DELETE OR UPDATE ON "public"."ledger_accounts" FOR EACH ROW EXECUTE FUNCTION "public"."ledger_accounts_guard"();



CREATE OR REPLACE TRIGGER "ledger_lines_append_only" BEFORE DELETE OR UPDATE ON "public"."ledger_lines" FOR EACH ROW EXECUTE FUNCTION "public"."ledger_append_only"();



CREATE CONSTRAINT TRIGGER "ledger_lines_balanced" AFTER INSERT ON "public"."ledger_lines" DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION "public"."ledger_lines_check"();



CREATE OR REPLACE TRIGGER "ledger_lines_no_truncate" BEFORE TRUNCATE ON "public"."ledger_lines" FOR EACH STATEMENT EXECUTE FUNCTION "public"."ledger_append_only"();



CREATE OR REPLACE TRIGGER "ledger_lines_post" AFTER INSERT ON "public"."ledger_lines" FOR EACH ROW EXECUTE FUNCTION "public"."ledger_post_line"();



CREATE OR REPLACE TRIGGER "ledger_transactions_append_only" BEFORE DELETE OR UPDATE ON "public"."ledger_transactions" FOR EACH ROW EXECUTE FUNCTION "public"."ledger_append_only"();



CREATE CONSTRAINT TRIGGER "ledger_transactions_balanced" AFTER INSERT ON "public"."ledger_transactions" DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION "public"."ledger_transactions_check"();



CREATE OR REPLACE TRIGGER "ledger_transactions_no_truncate" BEFORE TRUNCATE ON "public"."ledger_transactions" FOR EACH STATEMENT EXECUTE FUNCTION "public"."ledger_append_only"();



CREATE OR REPLACE TRIGGER "match_chats_delete_chat" AFTER DELETE ON "public"."match_chats" FOR EACH ROW EXECUTE FUNCTION "public"."delete_subtype_chat"();



CREATE OR REPLACE TRIGGER "profiles_open_wallet" AFTER INSERT ON "public"."profiles" FOR EACH ROW EXECUTE FUNCTION "public"."profiles_open_wallet"();



CREATE OR REPLACE TRIGGER "trg_lan_events_updated_at" BEFORE UPDATE ON "public"."lan_events" FOR EACH ROW EXECUTE FUNCTION "public"."set_updated_at"();



CREATE OR REPLACE TRIGGER "trg_league_events_updated_at" BEFORE UPDATE ON "public"."league_events" FOR EACH ROW EXECUTE FUNCTION "public"."set_updated_at"();



CREATE OR REPLACE TRIGGER "trg_league_parent_events_updated_at" BEFORE UPDATE ON "public"."league_parent_events" FOR EACH ROW EXECUTE FUNCTION "public"."set_updated_at"();



CREATE OR REPLACE TRIGGER "trg_wager_events_updated_at" BEFORE UPDATE ON "public"."wager_events" FOR EACH ROW EXECUTE FUNCTION "public"."set_updated_at"();



CREATE OR REPLACE TRIGGER "trg_xp_events_updated_at" BEFORE UPDATE ON "public"."xp_events" FOR EACH ROW EXECUTE FUNCTION "public"."set_updated_at"();



CREATE OR REPLACE TRIGGER "wallets_open_accounts" AFTER INSERT ON "public"."wallets" FOR EACH ROW EXECUTE FUNCTION "public"."wallets_open_accounts"();



CREATE OR REPLACE TRIGGER "wallets_unfreeze_guard" BEFORE UPDATE ON "public"."wallets" FOR EACH ROW EXECUTE FUNCTION "public"."wallets_unfreeze_guard"();



ALTER TABLE ONLY "public"."admin_audit_log"
    ADD CONSTRAINT "admin_audit_log_admin_id_fkey" FOREIGN KEY ("admin_id") REFERENCES "public"."users"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."admins"
    ADD CONSTRAINT "admins_user_id_fkey" FOREIGN KEY ("user_id") REFERENCES "public"."users"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."bracket_entries"
    ADD CONSTRAINT "bracket_entries_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."bracket_entries"
    ADD CONSTRAINT "bracket_entries_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_entries"
    ADD CONSTRAINT "bracket_entries_team_id_fkey" FOREIGN KEY ("team_id") REFERENCES "public"."teams"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_entry_players"
    ADD CONSTRAINT "bracket_entry_players_entry_id_fkey" FOREIGN KEY ("entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."bracket_entry_players"
    ADD CONSTRAINT "bracket_entry_players_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."bracket_entry_players"
    ADD CONSTRAINT "bracket_entry_players_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_entry_players"
    ADD CONSTRAINT "bracket_entry_players_team_id_fkey" FOREIGN KEY ("team_id") REFERENCES "public"."teams"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_event_admins"
    ADD CONSTRAINT "bracket_event_admins_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."bracket_event_admins"
    ADD CONSTRAINT "bracket_event_admins_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "bracket_events_host_profile_id_fkey" FOREIGN KEY ("host_profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "bracket_matches_bracket_id_fkey" FOREIGN KEY ("bracket_id") REFERENCES "public"."brackets"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "bracket_matches_entry_a_id_fkey" FOREIGN KEY ("entry_a_id") REFERENCES "public"."bracket_entries"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "bracket_matches_entry_b_id_fkey" FOREIGN KEY ("entry_b_id") REFERENCES "public"."bracket_entries"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "bracket_matches_loser_next_match_id_fkey" FOREIGN KEY ("loser_next_match_id") REFERENCES "public"."bracket_matches"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "bracket_matches_next_match_id_fkey" FOREIGN KEY ("next_match_id") REFERENCES "public"."bracket_matches"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_matches"
    ADD CONSTRAINT "bracket_matches_winner_entry_id_fkey" FOREIGN KEY ("winner_entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_seeds"
    ADD CONSTRAINT "bracket_seeds_bracket_id_fkey" FOREIGN KEY ("bracket_id") REFERENCES "public"."brackets"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."bracket_seeds"
    ADD CONSTRAINT "bracket_seeds_entry_id_fkey" FOREIGN KEY ("entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."brackets"
    ADD CONSTRAINT "brackets_created_by_profile_id_fkey" FOREIGN KEY ("created_by_profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."brackets"
    ADD CONSTRAINT "brackets_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."brackets"
    ADD CONSTRAINT "brackets_format_fkey" FOREIGN KEY ("format") REFERENCES "public"."bracket_formats"("key") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."chat_members"
    ADD CONSTRAINT "chat_members_account_id_fkey" FOREIGN KEY ("account_id") REFERENCES "public"."users"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."chat_members"
    ADD CONSTRAINT "chat_members_chat_id_fkey" FOREIGN KEY ("chat_id") REFERENCES "public"."chats"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."chat_members"
    ADD CONSTRAINT "chat_members_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."chat_messages"
    ADD CONSTRAINT "chat_messages_chat_id_fkey" FOREIGN KEY ("chat_id") REFERENCES "public"."chats"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."chat_messages"
    ADD CONSTRAINT "chat_messages_sender_profile_id_fkey" FOREIGN KEY ("sender_profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."cod_tournaments"
    ADD CONSTRAINT "cod_tournaments_site_id_fkey" FOREIGN KEY ("site_id") REFERENCES "public"."tournaments_parent"("id");



ALTER TABLE ONLY "public"."competitive_site_games"
    ADD CONSTRAINT "competitive_site_games_id_fkey" FOREIGN KEY ("id") REFERENCES "public"."competitive_sites"("id");



ALTER TABLE ONLY "public"."deposits"
    ADD CONSTRAINT "deposits_wallet_id_fkey" FOREIGN KEY ("wallet_id") REFERENCES "public"."wallets"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."entry_payments"
    ADD CONSTRAINT "entry_payments_entry_id_fkey" FOREIGN KEY ("entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."entry_payments"
    ADD CONSTRAINT "entry_payments_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."entry_payments"
    ADD CONSTRAINT "entry_payments_payer_wallet_id_fkey" FOREIGN KEY ("payer_wallet_id") REFERENCES "public"."wallets"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."entry_payments"
    ADD CONSTRAINT "entry_payments_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."event_claims"
    ADD CONSTRAINT "event_claims_account_id_fkey" FOREIGN KEY ("account_id") REFERENCES "public"."users"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."event_claims"
    ADD CONSTRAINT "event_claims_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."event_issue_actions"
    ADD CONSTRAINT "event_issue_actions_issue_id_fkey" FOREIGN KEY ("issue_id") REFERENCES "public"."event_issues"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."event_issue_actions"
    ADD CONSTRAINT "event_issue_actions_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."event_issues"
    ADD CONSTRAINT "event_issues_claimed_by_profile_id_fkey" FOREIGN KEY ("claimed_by_profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."event_issues"
    ADD CONSTRAINT "event_issues_closed_by_profile_id_fkey" FOREIGN KEY ("closed_by_profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."event_issues"
    ADD CONSTRAINT "event_issues_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."event_issues"
    ADD CONSTRAINT "event_issues_match_id_fkey" FOREIGN KEY ("match_id") REFERENCES "public"."bracket_matches"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."event_issues"
    ADD CONSTRAINT "event_issues_raised_by_entry_id_fkey" FOREIGN KEY ("raised_by_entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."event_pass_tiers"
    ADD CONSTRAINT "event_pass_tiers_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id");



ALTER TABLE ONLY "public"."event_pass_tiers"
    ADD CONSTRAINT "event_pass_tiers_pool_id_fkey" FOREIGN KEY ("pool_id") REFERENCES "public"."pass_pools"("id");



ALTER TABLE ONLY "public"."event_pass_tiers"
    ADD CONSTRAINT "event_pass_tiers_user_id_fkey" FOREIGN KEY ("user_id") REFERENCES "public"."users"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."event_registrations"
    ADD CONSTRAINT "event_registrations_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id");



ALTER TABLE ONLY "public"."event_registrations"
    ADD CONSTRAINT "event_registrations_pass_tier_id_fkey" FOREIGN KEY ("pass_tier_id") REFERENCES "public"."event_pass_tiers"("id");



ALTER TABLE ONLY "public"."event_registrations"
    ADD CONSTRAINT "event_registrations_user_id_fkey" FOREIGN KEY ("user_id") REFERENCES "public"."users"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."event_standings"
    ADD CONSTRAINT "event_standings_entry_id_fkey" FOREIGN KEY ("entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."event_standings"
    ADD CONSTRAINT "event_standings_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."events"
    ADD CONSTRAINT "events_user_id_fkey" FOREIGN KEY ("user_id") REFERENCES "public"."users"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "fk_bracket_events_format" FOREIGN KEY ("format") REFERENCES "public"."bracket_formats"("key") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "fk_bracket_events_game_id" FOREIGN KEY ("game_id") REFERENCES "public"."games"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "fk_bracket_events_game_mode_id" FOREIGN KEY ("game_mode_id") REFERENCES "public"."game_modes"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "fk_bracket_events_game_title_id" FOREIGN KEY ("game_title_id") REFERENCES "public"."game_titles"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."bracket_events"
    ADD CONSTRAINT "fk_bracket_events_ruleset_id" FOREIGN KEY ("ruleset_id") REFERENCES "public"."rulesets"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."team_invites"
    ADD CONSTRAINT "fk_team_invites_invited_by" FOREIGN KEY ("invited_by_profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."users"
    ADD CONSTRAINT "fk_users_default_profile" FOREIGN KEY ("id", "default_profile_id") REFERENCES "public"."profiles"("account_id", "id");



ALTER TABLE ONLY "public"."game_modes"
    ADD CONSTRAINT "game_modes_game_id_fkey" FOREIGN KEY ("game_id") REFERENCES "public"."games"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."game_title_modes"
    ADD CONSTRAINT "game_title_modes_mode_id_fkey" FOREIGN KEY ("mode_id") REFERENCES "public"."game_modes"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."game_title_modes"
    ADD CONSTRAINT "game_title_modes_title_id_fkey" FOREIGN KEY ("title_id") REFERENCES "public"."game_titles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."game_titles"
    ADD CONSTRAINT "game_titles_game_id_fkey" FOREIGN KEY ("game_id") REFERENCES "public"."games"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."general_form"
    ADD CONSTRAINT "general_form_form_id_fkey" FOREIGN KEY ("form_id") REFERENCES "public"."form_parent"("id");



ALTER TABLE ONLY "public"."hosts"
    ADD CONSTRAINT "hosts_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."lan_events"
    ADD CONSTRAINT "lan_events_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id");



ALTER TABLE ONLY "public"."lan_statistics"
    ADD CONSTRAINT "lan_statistics_stat_id_fkey" FOREIGN KEY ("stat_id") REFERENCES "public"."statistics"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."league_events"
    ADD CONSTRAINT "league_events_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id");



ALTER TABLE ONLY "public"."league_events"
    ADD CONSTRAINT "league_events_group_fkey" FOREIGN KEY ("group") REFERENCES "public"."league_parent_events"("name");



ALTER TABLE ONLY "public"."league_parent_events"
    ADD CONSTRAINT "league_parent_events_id_fkey" FOREIGN KEY ("id") REFERENCES "public"."events"("id");



ALTER TABLE ONLY "public"."ledger_accounts"
    ADD CONSTRAINT "ledger_accounts_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."ledger_accounts"
    ADD CONSTRAINT "ledger_accounts_wallet_id_fkey" FOREIGN KEY ("wallet_id") REFERENCES "public"."wallets"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."ledger_lines"
    ADD CONSTRAINT "ledger_lines_ledger_account_id_fkey" FOREIGN KEY ("ledger_account_id") REFERENCES "public"."ledger_accounts"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."ledger_lines"
    ADD CONSTRAINT "ledger_lines_transaction_id_fkey" FOREIGN KEY ("transaction_id") REFERENCES "public"."ledger_transactions"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."ledger_transactions"
    ADD CONSTRAINT "ledger_transactions_deposit_id_fkey" FOREIGN KEY ("deposit_id") REFERENCES "public"."deposits"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."ledger_transactions"
    ADD CONSTRAINT "ledger_transactions_entry_payment_id_fkey" FOREIGN KEY ("entry_payment_id") REFERENCES "public"."entry_payments"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."ledger_transactions"
    ADD CONSTRAINT "ledger_transactions_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."ledger_transactions"
    ADD CONSTRAINT "ledger_transactions_withdrawal_id_fkey" FOREIGN KEY ("withdrawal_id") REFERENCES "public"."withdrawals"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."match_chats"
    ADD CONSTRAINT "match_chats_chat_id_fkey" FOREIGN KEY ("chat_id") REFERENCES "public"."chats"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."match_chats"
    ADD CONSTRAINT "match_chats_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."bracket_events"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."match_chats"
    ADD CONSTRAINT "match_chats_match_id_fkey" FOREIGN KEY ("match_id") REFERENCES "public"."bracket_matches"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."match_decisions"
    ADD CONSTRAINT "match_decisions_decided_by_profile_id_fkey" FOREIGN KEY ("decided_by_profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."match_decisions"
    ADD CONSTRAINT "match_decisions_issue_id_fkey" FOREIGN KEY ("issue_id") REFERENCES "public"."event_issues"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."match_decisions"
    ADD CONSTRAINT "match_decisions_match_id_fkey" FOREIGN KEY ("match_id") REFERENCES "public"."bracket_matches"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."match_decisions"
    ADD CONSTRAINT "match_decisions_new_winner_entry_id_fkey" FOREIGN KEY ("new_winner_entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."match_decisions"
    ADD CONSTRAINT "match_decisions_prev_winner_entry_id_fkey" FOREIGN KEY ("prev_winner_entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."match_decisions"
    ADD CONSTRAINT "match_decisions_reverts_decision_id_fkey" FOREIGN KEY ("reverts_decision_id") REFERENCES "public"."match_decisions"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."match_reports"
    ADD CONSTRAINT "match_reports_entry_id_fkey" FOREIGN KEY ("entry_id") REFERENCES "public"."bracket_entries"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."match_reports"
    ADD CONSTRAINT "match_reports_match_id_fkey" FOREIGN KEY ("match_id") REFERENCES "public"."bracket_matches"("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;



ALTER TABLE ONLY "public"."match_reports"
    ADD CONSTRAINT "match_reports_reported_by_profile_id_fkey" FOREIGN KEY ("reported_by_profile_id") REFERENCES "public"."profiles"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."notifications"
    ADD CONSTRAINT "notifications_account_id_fkey" FOREIGN KEY ("account_id") REFERENCES "public"."users"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."organizations"
    ADD CONSTRAINT "organizations_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."pass_pools"
    ADD CONSTRAINT "pass_pools_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id");



ALTER TABLE ONLY "public"."player_comp_site_accounts"
    ADD CONSTRAINT "player_comp_site_accounts_player_id_fkey" FOREIGN KEY ("player_id") REFERENCES "public"."players"("profile_id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."player_comp_site_accounts"
    ADD CONSTRAINT "player_comp_site_accounts_site_id_fkey" FOREIGN KEY ("site_id") REFERENCES "public"."competitive_sites"("id");



ALTER TABLE ONLY "public"."players"
    ADD CONSTRAINT "players_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."profile_links"
    ADD CONSTRAINT "profile_links_profile_fkey" FOREIGN KEY ("account_id", "profile_id") REFERENCES "public"."profiles"("account_id", "id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."profiles"
    ADD CONSTRAINT "profiles_account_id_fkey" FOREIGN KEY ("account_id") REFERENCES "public"."users"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."rulesets"
    ADD CONSTRAINT "rulesets_game_id_fkey" FOREIGN KEY ("game_id") REFERENCES "public"."games"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."rulesets"
    ADD CONSTRAINT "rulesets_game_title_id_fkey" FOREIGN KEY ("game_title_id") REFERENCES "public"."game_titles"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."site_statistics"
    ADD CONSTRAINT "site_statistics_stat_id_fkey" FOREIGN KEY ("stat_id") REFERENCES "public"."statistics"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."statistics"
    ADD CONSTRAINT "statistics_user_id_fkey" FOREIGN KEY ("user_id") REFERENCES "public"."users"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."team_games"
    ADD CONSTRAINT "team_games_game_id_fkey" FOREIGN KEY ("game_id") REFERENCES "public"."games"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."team_games"
    ADD CONSTRAINT "team_games_team_id_fkey" FOREIGN KEY ("team_id") REFERENCES "public"."teams"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."team_invites"
    ADD CONSTRAINT "team_invites_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."team_invites"
    ADD CONSTRAINT "team_invites_team_id_fkey" FOREIGN KEY ("team_id") REFERENCES "public"."teams"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."team_members"
    ADD CONSTRAINT "team_members_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."team_members"
    ADD CONSTRAINT "team_members_team_id_fkey" FOREIGN KEY ("team_id") REFERENCES "public"."teams"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."teams"
    ADD CONSTRAINT "teams_owner_profile_id_fkey" FOREIGN KEY ("owner_profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."tournament_statistics"
    ADD CONSTRAINT "tournament_statistics_stat_id_fkey" FOREIGN KEY ("stat_id") REFERENCES "public"."statistics"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."venues"
    ADD CONSTRAINT "venues_profile_id_fkey" FOREIGN KEY ("profile_id") REFERENCES "public"."profiles"("id") ON DELETE CASCADE;



ALTER TABLE ONLY "public"."wager_events"
    ADD CONSTRAINT "wager_events_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id");



ALTER TABLE ONLY "public"."wallets"
    ADD CONSTRAINT "wallets_account_id_fkey" FOREIGN KEY ("account_id") REFERENCES "public"."users"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."withdrawals"
    ADD CONSTRAINT "withdrawals_decided_by_account_id_fkey" FOREIGN KEY ("decided_by_account_id") REFERENCES "public"."users"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."withdrawals"
    ADD CONSTRAINT "withdrawals_requested_by_account_id_fkey" FOREIGN KEY ("requested_by_account_id") REFERENCES "public"."users"("id") ON DELETE SET NULL;



ALTER TABLE ONLY "public"."withdrawals"
    ADD CONSTRAINT "withdrawals_wallet_id_fkey" FOREIGN KEY ("wallet_id") REFERENCES "public"."wallets"("id") ON DELETE RESTRICT;



ALTER TABLE ONLY "public"."xp_events"
    ADD CONSTRAINT "xp_events_event_id_fkey" FOREIGN KEY ("event_id") REFERENCES "public"."events"("id");



ALTER TABLE "public"."admin_audit_log" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."admins" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."alembic_version" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."bracket_entries" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."bracket_entry_players" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."bracket_event_admins" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."bracket_events" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."bracket_formats" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."bracket_matches" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."bracket_seeds" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."brackets" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."chat_members" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."chat_messages" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."chats" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."cod_tournaments" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."competitive_site_games" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."competitive_sites" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."deposits" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."entry_payments" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."event_claims" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."event_issue_actions" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."event_issues" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."event_pass_tiers" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."event_registrations" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."event_standings" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."events" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."form_parent" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."game_modes" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."game_title_modes" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."game_titles" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."games" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."general_form" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."hosts" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."lan_events" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."lan_statistics" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."league_events" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."league_parent_events" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."ledger_accounts" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."ledger_lines" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."ledger_transactions" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."match_chats" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."match_decisions" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."match_reports" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."notifications" ENABLE ROW LEVEL SECURITY;


CREATE POLICY "notifications_select_own" ON "public"."notifications" FOR SELECT TO "authenticated" USING (("account_id" = ( SELECT "auth"."uid"() AS "uid")));



ALTER TABLE "public"."organizations" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."pass_pools" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."player_comp_site_accounts" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."players" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."profile_links" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."profiles" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."rulesets" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."site_statistics" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."statistics" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."team_games" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."team_invites" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."team_members" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."teams" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."tournament_statistics" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."users" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."venues" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."wager_events" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."wallets" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."withdrawals" ENABLE ROW LEVEL SECURITY;


ALTER TABLE "public"."xp_events" ENABLE ROW LEVEL SECURITY;




ALTER PUBLICATION "supabase_realtime" OWNER TO "postgres";






ALTER PUBLICATION "supabase_realtime" ADD TABLE ONLY "public"."notifications";



GRANT USAGE ON SCHEMA "public" TO "postgres";
GRANT USAGE ON SCHEMA "public" TO "anon";
GRANT USAGE ON SCHEMA "public" TO "authenticated";
GRANT USAGE ON SCHEMA "public" TO "service_role";










































































































































































































































































































































































































































































































































































































































































































































REVOKE ALL ON FUNCTION "public"."is_open_chat_member"("topic" "text") FROM PUBLIC;
GRANT ALL ON FUNCTION "public"."is_open_chat_member"("topic" "text") TO "authenticated";


















GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."admin_audit_log" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."admins" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."alembic_version" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."alembic_version" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."alembic_version" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_entries" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_entries" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_entries" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_entry_players" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_entry_players" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_entry_players" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_event_admins" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_event_admins" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_event_admins" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_events" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_events" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_events" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_formats" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_formats" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_formats" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_matches" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_matches" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_matches" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_seeds" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_seeds" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."bracket_seeds" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."brackets" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."brackets" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."brackets" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chat_members" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chat_members" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chat_members" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chat_messages" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chat_messages" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chat_messages" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chats" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chats" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."chats" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."cod_tournaments" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."cod_tournaments" TO "authenticated";
GRANT ALL ON TABLE "public"."cod_tournaments" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."competitive_site_games" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."competitive_site_games" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."competitive_site_games" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."competitive_sites" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."competitive_sites" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."competitive_sites" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."deposits" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."deposits" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."deposits" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."entry_payments" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."entry_payments" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."entry_payments" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_claims" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_claims" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_claims" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_issue_actions" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_issue_actions" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_issue_actions" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_issues" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_issues" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_issues" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_pass_tiers" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_pass_tiers" TO "authenticated";
GRANT ALL ON TABLE "public"."event_pass_tiers" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_registrations" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_registrations" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_registrations" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_standings" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_standings" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."event_standings" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."events" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."events" TO "authenticated";
GRANT ALL ON TABLE "public"."events" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."form_parent" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."form_parent" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."form_parent" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_modes" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_modes" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_modes" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_title_modes" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_title_modes" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_title_modes" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_titles" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_titles" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."game_titles" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."games" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."games" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."games" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."general_form" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."general_form" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."general_form" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."hosts" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."hosts" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."hosts" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."lan_events" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."lan_events" TO "authenticated";
GRANT ALL ON TABLE "public"."lan_events" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."lan_statistics" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."lan_statistics" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."lan_statistics" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."league_events" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."league_events" TO "authenticated";
GRANT ALL ON TABLE "public"."league_events" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."league_parent_events" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."league_parent_events" TO "authenticated";
GRANT ALL ON TABLE "public"."league_parent_events" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_accounts" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_accounts" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_accounts" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_lines" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_lines" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_lines" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_transactions" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_transactions" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."ledger_transactions" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_chats" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_chats" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_chats" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_decisions" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_decisions" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_decisions" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_reports" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_reports" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."match_reports" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."notifications" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."notifications" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."notifications" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."organizations" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."organizations" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."organizations" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."pass_pools" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."pass_pools" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."pass_pools" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."player_comp_site_accounts" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."player_comp_site_accounts" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."player_comp_site_accounts" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."players" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."players" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."players" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."profile_links" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."profile_links" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."profile_links" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."profiles" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."profiles" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."profiles" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."rulesets" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."rulesets" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."rulesets" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."site_statistics" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."site_statistics" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."site_statistics" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."statistics" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."statistics" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."statistics" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_games" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_games" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_games" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_invites" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_invites" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_invites" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_members" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_members" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."team_members" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."teams" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."teams" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."teams" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."tournament_statistics" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."tournament_statistics" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."tournament_statistics" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."tournaments_parent" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."tournaments_parent" TO "authenticated";
GRANT ALL ON TABLE "public"."tournaments_parent" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."users" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."users" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."users" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."venues" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."venues" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."venues" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."wager_events" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."wager_events" TO "authenticated";
GRANT ALL ON TABLE "public"."wager_events" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."wallets" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."wallets" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."wallets" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."withdrawals" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."withdrawals" TO "authenticated";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."withdrawals" TO "service_role";



GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."xp_events" TO "anon";
GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLE "public"."xp_events" TO "authenticated";
GRANT ALL ON TABLE "public"."xp_events" TO "service_role";









ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT ALL ON SEQUENCES TO "postgres";






ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT ALL ON FUNCTIONS TO "postgres";






ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT ALL ON TABLES TO "postgres";
ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLES TO "anon";
ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLES TO "authenticated";
ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT REFERENCES,TRIGGER,TRUNCATE,MAINTAIN ON TABLES TO "service_role";































