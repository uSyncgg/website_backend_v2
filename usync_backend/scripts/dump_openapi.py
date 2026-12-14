"""
Writes the API's OpenAPI schema to openapi.json, which the frontend generates its types from.

Imports the app without starting it, so it needs no database or real secrets.

    uv run --locked python scripts/dump_openapi.py          # regenerate openapi.json
    uv run --locked python scripts/dump_openapi.py --check  # fail if openapi.json is stale (CI)
"""

import argparse
import json
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCHEMA_FILE = BACKEND_DIR / "openapi.json"
REGENERATE_COMMAND = "uv run --locked python scripts/dump_openapi.py"

# Set before importing the app, so a real URL in .env is never used. The engine doesn't connect
# on import, so the value only has to parse.
os.environ["ASYNC_SUPABASE_CONNECTION_URL"] = "postgresql+asyncpg://dummy:dummy@localhost/dummy"
sys.path.insert(0, str(BACKEND_DIR))

from main import app


def render_schema() -> str:
    return json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="fail if openapi.json is stale instead of writing it"
    )
    arguments = parser.parse_args()

    schema = render_schema()

    if not arguments.check:
        SCHEMA_FILE.write_text(schema, encoding="utf-8")
        print(f"Wrote {SCHEMA_FILE.relative_to(BACKEND_DIR)}")
        return 0

    committed = SCHEMA_FILE.read_text(encoding="utf-8") if SCHEMA_FILE.exists() else ""
    if committed != schema:
        print(
            f"{SCHEMA_FILE.relative_to(BACKEND_DIR)} is stale: it doesn't match the Pydantic models.\n"
            f"Regenerate it from usync_backend/ with: {REGENERATE_COMMAND}\n"
            "Then regenerate the API types in the paired frontend PR.",
            file=sys.stderr,
        )
        return 1

    print(f"{SCHEMA_FILE.relative_to(BACKEND_DIR)} is up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
