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

**Running the tests deletes everything in your local database's `public` schema**, except the
rows migrations add, such as games. They only ever touch `127.0.0.1:54322`, and ignore `.env`.

1. Stop the local backend. Its sweepers use the same database and would act on test data.
2. Start local Supabase: `supabase start`
3. Migrate the database and run every test:

```sh
uv run --locked pytest
```

The migration tests use up Postgres's limit on columns per table, which counts dropped ones. When
too few are left, the run starts with `supabase db reset --local`. That also deletes local logins and
stored files.

Run one copy at a time: each test wipes the database the others are using.

## Address search settings

The address search uses OpenStreetMap's Nominatim, under its
[usage policy](https://operations.osmfoundation.org/policies/nominatim/).

- `NOMINATIM_CONTACT` (required, or the app won't start): an email address or URL sent with every
  request, so its operators can reach us.
- `NOMINATIM_URL` (optional): another Nominatim server's base URL, if we have to leave the public
  one. Defaults to `https://nominatim.openstreetmap.org`.
