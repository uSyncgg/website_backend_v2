# uSync Backend

Run these from `usync_backend/`. CI runs all but the tests on every PR.

## Linting and formatting

```sh
uv run --locked ruff check
uv run --locked ruff format --check
```

## Type checking

```sh
uv run --locked mypy
```

Modules that aren't clean yet are listed in the mypy overrides in `pyproject.toml`.
That list may only shrink.

## Tests

**Running the tests deletes everything in your local database's `public` schema**, except the
rows migrations add, such as games. They only ever touch `127.0.0.1:54322`, and ignore `.env`.

1. Stop the local backend. Its sweepers use the same database and would act on test data.
2. Start local Supabase: `supabase start`
3. Migrate the database and run every test:

```sh
uv run --locked pytest
```

Run one copy at a time: each test wipes the database the others are using.
