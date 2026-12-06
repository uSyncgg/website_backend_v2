#!/usr/bin/env bash
# Checks that an empty DB + `alembic upgrade head` matches a reference DB (ADR backend-0003).
# Three checks: schema dump, objects we own in Supabase's realtime schema, reference rows.
#
# Usage: scripts/check_schema_parity.sh <reference-db-url>
# Reads the reference DB only. WIPES the local Supabase DB.
set -euo pipefail

REF_URL=${1:?usage: $0 <reference-db-url>}
CLI_VERSION=3.5.0
cd "$(dirname "$0")/.."

if [[ "$(supabase --version)" != "$CLI_VERSION" ]]; then
  echo "Need Supabase CLI $CLI_VERSION, found $(supabase --version)" >&2
  exit 2
fi

OUT=.schema-parity
rm -rf "$OUT" && mkdir -p "$OUT"

supabase start -x studio,imgproxy,mailpit,edge-runtime,logflare,vector,supavisor >/dev/null
supabase db reset --local >/dev/null
LOCAL_URL=$(supabase status -o env | sed -n 's/^DB_URL="\(.*\)"$/\1/p')

echo "== alembic upgrade head on empty local DB"
SUPABASE_CONNECTION_URL="$LOCAL_URL" uv run alembic upgrade head

# Rows that must match: Supabase-schema objects we own, and reference data.
QUERIES=$(cat <<'SQL'
realtime_policies|SELECT policyname, cmd, roles::text, qual, with_check FROM pg_policies WHERE schemaname = 'realtime' ORDER BY 1
realtime_publication|SELECT schemaname, tablename FROM pg_publication_tables WHERE pubname = 'supabase_realtime' ORDER BY 1, 2
games|SELECT row_to_json(t)::text FROM games t ORDER BY 1
game_titles|SELECT row_to_json(t)::text FROM game_titles t ORDER BY 1
bracket_formats|SELECT row_to_json(t)::text FROM bracket_formats t ORDER BY 1
game_modes|SELECT row_to_json(t)::text FROM game_modes t ORDER BY 1
game_title_modes|SELECT row_to_json(t)::text FROM game_title_modes t ORDER BY 1
rulesets|SELECT row_to_json(t)::text FROM rulesets t ORDER BY 1
system_ledger_accounts|SELECT type FROM ledger_accounts WHERE wallet_id IS NULL AND event_id IS NULL ORDER BY 1
SQL
)

query_all() {  # <db-url> <out-prefix>
  QUERIES="$QUERIES" uv run python - "$1" "$2" <<'PY'
import os, sys, psycopg2
url, prefix = sys.argv[1], sys.argv[2]
with psycopg2.connect(url) as conn:
    conn.set_session(readonly=True)
    for line in os.environ["QUERIES"].splitlines():
        name, sql = line.split("|", 1)
        # A failing query aborts the check: identical errors on both sides must not pass.
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = [" | ".join(map(str, r)) for r in cur.fetchall()]
        with open(f"{prefix}-{name}.txt", "w") as f:
            f.write("\n".join(rows) + "\n")
PY
}

echo "== dumping reference and local"
supabase db dump --db-url "$REF_URL" -f "$OUT/ref-schema.sql" 2>/dev/null
supabase db dump --local -f "$OUT/local-schema.sql" 2>/dev/null
query_all "$REF_URL" "$OUT/ref"
query_all "$LOCAL_URL" "$OUT/local"

# Postgres prints `(ARRAY['a'::character varying])::"text"[]` back as
# `ARRAY[('a'::character varying)::"text"]` once that SQL is re-run. Same meaning;
# rewrite the first form to the second in both dumps so only real differences show.
uv run python - "$OUT/ref-schema.sql" "$OUT/local-schema.sql" <<'PY'
import re, sys
item = r"'(?:[^']|'')*'::character varying"
pattern = re.compile(rf'\(ARRAY\[((?:{item})(?:, {item})*)\]\)::"text"\[\]')
def rewrite(m):
    items = re.findall(item, m.group(1))
    return "ARRAY[" + ", ".join(f'({i})::"text"' for i in items) + "]"
# Exact one-offs Postgres reprints the same way: nested ANDs come back flattened.
reprinted = {
    '((("best_of" >= 1) AND ("best_of" <= 9)) AND ((("best_of")::integer % 2) = 1))':
    '(("best_of" >= 1) AND ("best_of" <= 9) AND ((("best_of")::integer % 2) = 1))',
}
for path in sys.argv[1:]:
    with open(path) as f:
        sql = pattern.sub(rewrite, f.read())
    for before, after in reprinted.items():
        sql = sql.replace(before, after)
    with open(path, "w") as f:
        f.write(sql)
PY

FAILED=0
for ref in "$OUT"/ref-*; do
  name=${ref#"$OUT"/ref-}
  if diff -u -B "$ref" "$OUT/local-$name" >"$OUT/diff-$name.diff"; then
    echo "PASS $name"
  else
    echo "FAIL $name (see $OUT/diff-$name.diff)"
    FAILED=1
  fi
done
exit $FAILED
