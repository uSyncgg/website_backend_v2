"""
Runs the pgTAP tests on a throwaway database with this branch's migrations, like pytest's.

Needs local Supabase running. Never touches your own local database.

    uv run --locked python scripts/run_pgtap.py
"""

import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from tests.support.local_database import MIGRATIONS_URL, DatabaseNotBuiltError, run_database


def main() -> int:
    try:
        with run_database():
            return subprocess.run(
                ["supabase", "test", "db", f"--remote={MIGRATIONS_URL}"],
                cwd=BACKEND_DIR,
                check=False,
            ).returncode
    except DatabaseNotBuiltError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
