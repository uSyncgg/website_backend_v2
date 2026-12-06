"""
Checks that an empty DB + `alembic upgrade head` matches a reference DB (ADR backend-0003).

Three checks: the `public` schema dump, the objects we own in Supabase's realtime schema, and
the reference rows the baseline seeds.

Reads the reference DB only. WIPES the local Supabase DB.

    SCHEMA_PARITY_REFERENCE_URL=postgresql://... uv run python scripts/check_schema_parity.py

SCHEMA_PARITY_REFERENCE_URL can also live in .env.
"""

import difflib
import os
import re
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BACKEND_DIR / ".schema-parity"
REFERENCE_ROWS_FILES = sorted((BACKEND_DIR / "alembic" / "baseline").glob("*_reference_rows.sql"))
REFERENCE_URL_VARIABLE = "SCHEMA_PARITY_REFERENCE_URL"

# Dump formatting differs between CLI versions; both dumps must come from the same one.
REQUIRED_SUPABASE_CLI_VERSION = (BACKEND_DIR / ".supabase-cli-version").read_text().strip()
UNUSED_LOCAL_SERVICES = "studio,imgproxy,mailpit,edge-runtime,logflare,vector,supavisor"

REALTIME_QUERIES = {
    "realtime_policies": "SELECT policyname, cmd, roles::text, qual, with_check FROM pg_policies WHERE schemaname = 'realtime' ORDER BY 1",
    "realtime_publication": "SELECT schemaname, tablename FROM pg_publication_tables WHERE pubname = 'supabase_realtime' ORDER BY 1, 2",
}

INSERT_PATTERN = re.compile(r"INSERT INTO (public\.\w+) \(([^)]*)\) VALUES")
VARCHAR_LITERAL = r"'(?:[^']|'')*'::character varying"
VARCHAR_ARRAY_CAST = re.compile(
    rf'\(ARRAY\[((?:{VARCHAR_LITERAL})(?:, {VARCHAR_LITERAL})*)\]\)::"text"\[\]'
)
BOOLEAN_EXPRESSION_START = re.compile(r"\b(?:CHECK|USING) \(")


@dataclass(frozen=True)
class ReferenceTable:
    name: str
    columns: str


@dataclass(frozen=True)
class CheckResult:
    name: str
    differences: list[str]


def run_command(arguments: list[str], environment: dict[str, str] | None = None) -> str:
    completed = subprocess.run(
        arguments, check=False, cwd=BACKEND_DIR, env=environment, capture_output=True, text=True
    )
    if completed.returncode != 0:
        sys.exit(
            f"`{' '.join(arguments[:3])} ...` failed ({completed.returncode}):\n{completed.stderr or completed.stdout}"
        )
    return completed.stdout


def reference_tables() -> list[ReferenceTable]:
    # The seed files are the single list of reference tables; the check follows whatever they insert.
    tables = []
    for path in REFERENCE_ROWS_FILES:
        tables += [
            ReferenceTable(name, columns)
            for name, columns in INSERT_PATTERN.findall(path.read_text())
        ]
    if not tables:
        sys.exit("No INSERT statements found in alembic/baseline/*_reference_rows.sql")
    return tables


def start_empty_local_database() -> str:
    version = run_command(["supabase", "--version"]).strip()
    if version != REQUIRED_SUPABASE_CLI_VERSION:
        sys.exit(f"Need Supabase CLI {REQUIRED_SUPABASE_CLI_VERSION}, found {version}")
    run_command(["supabase", "start", "-x", UNUSED_LOCAL_SERVICES])
    run_command(["supabase", "db", "reset", "--local"])
    status = run_command(["supabase", "status", "-o", "env"])
    match = re.search(r'^DB_URL="(.*)"$', status, re.MULTILINE)
    if match is None:
        sys.exit("`supabase status` printed no DB_URL")
    return match.group(1)


def migrate_local_database(local_url: str) -> None:
    # Explicit override: .env's SUPABASE_CONNECTION_URL points at prod and must never reach alembic here.
    run_command(
        ["uv", "run", "alembic", "upgrade", "head"],
        {**os.environ, "SUPABASE_CONNECTION_URL": local_url},
    )


def dump_schema(connection_arguments: list[str], path: Path) -> str:
    run_command(["supabase", "db", "dump", *connection_arguments, "-f", str(path)])
    return normalize_dump(path.read_text())


def normalize_dump(sql: str) -> str:
    # Postgres reprints some expressions once their SQL is re-run. Same meaning; apply the
    # reprint to both dumps so only real differences show.
    sql = VARCHAR_ARRAY_CAST.sub(rewrite_varchar_array_cast, sql)
    return "\n".join(flatten_boolean_expressions(line) for line in sql.splitlines() if line.strip())


def rewrite_varchar_array_cast(match: re.Match[str]) -> str:
    # `(ARRAY['a'::character varying])::"text"[]` comes back as `ARRAY[('a'::character varying)::"text"]`.
    items = re.findall(VARCHAR_LITERAL, match.group(1))
    return "ARRAY[" + ", ".join(f'({item})::"text"' for item in items) + "]"


def flatten_boolean_expressions(line: str) -> str:
    output = []
    position = 0
    for match in BOOLEAN_EXPRESSION_START.finditer(line):
        if match.start() < position:
            continue
        open_index = match.end() - 1
        close_index = matching_parenthesis(line, open_index)
        output.append(line[position:open_index])
        output.append("(" + flatten_left_nesting(line[open_index + 1 : close_index]) + ")")
        position = close_index + 1
    output.append(line[position:])
    return "".join(output)


def flatten_left_nesting(expression: str) -> str:
    # Postgres's parser merges a left operand that uses the same operator: `((a AND b) AND c)`
    # is stored, and printed back, as `(a AND b AND c)`.
    expression = rewrite_inner_groups(expression)
    operator = sole_top_level_operator(expression)
    if operator is None:
        return expression
    operands = split_top_level(expression, operator)
    first = operands[0]
    if is_wrapped(first) and sole_top_level_operator(first[1:-1]) == operator:
        operands[0] = first[1:-1]
    return operator.join(operands)


def rewrite_inner_groups(expression: str) -> str:
    output = []
    position = 0
    while (open_index := find_top_level(expression, "(", position)) != -1:
        close_index = matching_parenthesis(expression, open_index)
        output.append(expression[position:open_index])
        output.append("(" + flatten_left_nesting(expression[open_index + 1 : close_index]) + ")")
        position = close_index + 1
    output.append(expression[position:])
    return "".join(output)


def sole_top_level_operator(expression: str) -> str | None:
    found = {
        operator for operator in (" AND ", " OR ") if len(split_top_level(expression, operator)) > 1
    }
    return found.pop() if len(found) == 1 else None


def is_wrapped(expression: str) -> bool:
    return expression.startswith("(") and matching_parenthesis(expression, 0) == len(expression) - 1


def split_top_level(expression: str, separator: str) -> list[str]:
    parts = []
    start = 0
    while (index := find_top_level(expression, separator, start)) != -1:
        parts.append(expression[start:index])
        start = index + len(separator)
    parts.append(expression[start:])
    return parts


def find_top_level(expression: str, target: str, start: int) -> int:
    depth = 0
    quote: str | None = None
    for index in range(start, len(expression)):
        character = expression[index]
        if quote:
            if character == quote:
                quote = None
        elif character in "'\"":
            quote = character
        elif depth == 0 and expression.startswith(target, index):
            return index
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
    return -1


def matching_parenthesis(text: str, open_index: int) -> int:
    close_index = find_top_level(text, ")", open_index + 1)
    if close_index == -1:
        sys.exit(f"Unbalanced parentheses in dump line: {text}")
    return close_index


def query_rows(url: str, sql: str) -> list[str]:
    # A failing query aborts the check: identical errors on both sides must not pass.
    with closing(psycopg2.connect(url)) as connection:
        connection.set_session(readonly=True)
        with connection.cursor() as cursor:
            cursor.execute(sql)
            return [" | ".join(map(str, row)) for row in cursor.fetchall()]


def compare(name: str, reference: list[str], local: list[str]) -> CheckResult:
    for side, lines in (("reference", reference), ("local", local)):
        (OUTPUT_DIR / f"{side}-{name}.txt").write_text("\n".join(lines) + "\n")
    differences = list(difflib.unified_diff(reference, local, "reference", "local", lineterm=""))
    return CheckResult(name, differences)


def compare_reference_rows(
    table: ReferenceTable, reference_url: str, local_url: str
) -> CheckResult:
    # The reference DB may hold more rows than the seed (e.g. users' ledger accounts), so check
    # that every seeded row exists there unchanged rather than comparing whole tables.
    sql = f"SELECT {table.columns} FROM {table.name} ORDER BY 1"
    seeded = query_rows(local_url, sql)
    reference = set(query_rows(reference_url, sql))
    missing = [f"-{row}" for row in seeded if row not in reference]
    return CheckResult(table.name, missing)


def run_checks(reference_url: str, local_url: str) -> list[CheckResult]:
    reference_schema = dump_schema(["--db-url", reference_url], OUTPUT_DIR / "reference-schema.sql")
    local_schema = dump_schema(["--local"], OUTPUT_DIR / "local-schema.sql")
    results = [compare("schema", reference_schema.splitlines(), local_schema.splitlines())]
    for name, sql in REALTIME_QUERIES.items():
        results.append(compare(name, query_rows(reference_url, sql), query_rows(local_url, sql)))
    for table in reference_tables():
        results.append(compare_reference_rows(table, reference_url, local_url))
    return results


def main() -> int:
    load_dotenv(BACKEND_DIR / ".env")
    reference_url = os.environ.get(REFERENCE_URL_VARIABLE)
    if not reference_url:
        sys.exit(f"Set {REFERENCE_URL_VARIABLE} to the reference DB's connection URL.")
    OUTPUT_DIR.mkdir(exist_ok=True)
    for stale in OUTPUT_DIR.iterdir():
        stale.unlink()

    local_url = start_empty_local_database()
    print("== alembic upgrade head on empty local DB")
    migrate_local_database(local_url)
    print("== comparing reference and local")
    results = run_checks(reference_url, local_url)

    for result in results:
        if result.differences:
            diff_path = OUTPUT_DIR / f"diff-{result.name}.diff"
            diff_path.write_text("\n".join(result.differences) + "\n")
            print(f"FAIL {result.name} (see {diff_path.relative_to(BACKEND_DIR)})")
        else:
            print(f"PASS {result.name}")
    return 1 if any(result.differences for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
