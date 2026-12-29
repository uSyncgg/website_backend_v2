import os
from collections.abc import Iterable


def require_settings(names: Iterable[str]) -> None:
    """
    Raises a RuntimeError naming every one of these environment variables that's missing or blank.
    """

    missing = [name for name in names if not os.getenv(name, "").strip()]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")


def required_setting(name: str) -> str:
    """
    The environment variable's value, or a RuntimeError naming it if it's missing or blank.
    """

    require_settings([name])
    return os.environ[name]


def setting_or(name: str, default: str) -> str:
    """The environment variable's value, or the default if it's missing or blank."""

    return os.getenv(name, "").strip() or default
