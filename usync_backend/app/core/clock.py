from datetime import UTC, datetime


def now() -> datetime:
    """
    The current time in UTC. Call it as clock.now(), so a local variable can be named now.
    Tests never patch it: they backdate rows instead (ADR backend-0006).
    """

    return datetime.now(UTC)
