from typing import Any

from sqlalchemy import CursorResult, Result


def affected_rows(result: Result[Any]) -> int:
    """
    How many rows an UPDATE or DELETE without RETURNING changed. SQLAlchemy types
    AsyncSession.execute() as a Result, but those statements give a CursorResult.
    """

    if not isinstance(result, CursorResult):
        raise TypeError(f"{type(result).__name__} doesn't count rows")
    return result.rowcount
