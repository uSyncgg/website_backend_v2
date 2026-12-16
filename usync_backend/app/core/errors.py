from typing import ClassVar


class DomainError(Exception):
    """
    Something the caller asked for can't be done. Raise one of the subclasses: main.py turns it
    into a response with that subclass's status code and the message as its detail.

    ::param message what went wrong, in words the frontend can show the user
    """

    status_code: ClassVar[int]

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFound(DomainError):
    """It doesn't exist, or the caller isn't allowed to know it does."""

    status_code = 404


class NotAllowed(DomainError):
    """The caller can't do this to this thing."""

    status_code = 403


class Conflict(DomainError):
    """It can't happen in the current state: wrong stage, duplicate, full or already done."""

    status_code = 409


class Invalid(DomainError):
    """The input breaks a business rule that schema validation can't catch."""

    status_code = 422
