# uSync Backend

CI runs these checks on every PR. Run them locally from `usync_backend/`.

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
