# uSync Backend

Run these from `usync_backend/`. CI runs all of them on every PR.

## Linting and formatting

```sh
uv run --locked ruff check
uv run --locked ruff format --check
```

## Type checking

```sh
uv run --locked mypy
```

## API schema

`openapi.json` is the API's OpenAPI schema; the frontend generates its API types from it. CI fails
if it doesn't match the Pydantic models. Regenerate it after changing a route or schema (no
database or secrets needed):

```sh
uv run --locked python scripts/dump_openapi.py
```

## Tests

With local Supabase running (`supabase start`):

```sh
uv run --locked pytest tests/test_payout.py  # one file
uv run --locked pytest                       # everything
uv run --locked pytest -n 4                  # everything, faster, if the machine is free
```

Each run builds its own database on `127.0.0.1:54322` from this branch's migrations, which takes a
few seconds, and drops it at the end. So:

- Your own local database is never touched, and the local backend can stay up.
- Runs can go at the same time, on any branches. With `-n 4`, two at most.
- `.env` and database settings in your shell are ignored.
- A killed run's database is dropped by the next run.

`-n 4` runs tests in four parallel workers, each with a copy of the run's database. Locally, don't
go above 4 workers, or two `-n 4` runs at once. Postgres allows 100 connections and local Supabase
holds about 25. A `-n 4` run usually peaks at about 20, but can use up to 45: 11 per worker, and one
for the run.

Starting workers takes a while, so a few tests are quicker without them. Test names have to be the
same in every worker, so don't parametrize on random values.

Which tests to run locally, and which to leave to CI, is in the home repo's
[docs/TESTING.md](https://github.com/uSyncgg/home-repository/blob/staging/docs/TESTING.md).

CI also runs the pgTAP tests in `supabase/tests`. If you change database permissions, run them
locally too, on a throwaway database built the same way:

```sh
uv run --locked python scripts/run_pgtap.py
```

## Address search settings

The address search uses OpenStreetMap's Nominatim, under its
[usage policy](https://operations.osmfoundation.org/policies/nominatim/).

- `NOMINATIM_CONTACT` (required, or the app won't start): an email address or URL sent with every
  request, so its operators can reach us.
- `NOMINATIM_URL` (optional): another Nominatim server's base URL, if we have to leave the public
  one. Defaults to `https://nominatim.openstreetmap.org`.
