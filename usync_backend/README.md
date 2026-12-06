# uSync Backend

## Type checking

Run the same check CI does, from `usync_backend/`:

```sh
uv run --locked mypy
```

Modules that aren't clean yet are listed in the mypy overrides in `pyproject.toml`.
That list may only shrink.
