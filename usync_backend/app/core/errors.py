from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import ClassVar, Self, TypedDict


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


class FieldError(TypedDict):
    # As the client names it, so in camelCase.
    field: str
    message: str


class InvalidFields(Invalid):
    """
    Input with problems the caller can fix one field at a time. The response lists each one, and
    its detail is every message in a row, for clients that only show the detail.

    ::param errors what's wrong, at least one
    """

    def __init__(self, errors: Sequence[FieldError]) -> None:
        super().__init__(" ".join(error["message"] for error in errors))
        self.errors = list(errors)

    @classmethod
    def one(cls, field: str, message: str) -> Self:
        return cls([FieldError(field=field, message=message)])


class FieldProblems:
    """Gathers problems from several checks, so the caller hears about all of them at once."""

    def __init__(self) -> None:
        self._errors: list[FieldError] = []
        self._unusable: set[str] = set()

    def add(self, field: str, message: str) -> None:
        if field not in self._unusable:
            self._errors.append(FieldError(field=field, message=message))

    def add_unusable(self, field: str, message: str) -> None:
        """
        A value that had to be left out before the other checks. To them it looks missing, so
        whatever they add about the field is dropped.
        """

        self.add(field, message)
        self._unusable.add(field)

    @contextmanager
    def gathering(self) -> Iterator[None]:
        """
        Keeps the InvalidFields raised inside and carries on after the block. Anything assigned
        inside is only safe to use once raise_if_any has passed.
        """

        try:
            yield
        except InvalidFields as refused:
            for error in refused.errors:
                self.add(error["field"], error["message"])

    def raise_if_any(self) -> None:
        if self._errors:
            raise self.refusal()

    def refusal(self) -> Exception:
        """The error itself, for a caller that has just added a problem."""

        return InvalidFields(self._errors)


class ProblemsFound(Exception):
    """
    What AllProblems raises. Not a DomainError, because it's an answer for whoever asked what's
    wrong, not a refusal for the client.

    ::param errors what's wrong with single fields
    ::param refusals the other reasons. There's at least one error or refusal
    """

    def __init__(self, errors: Sequence[FieldError], refusals: Sequence[str]) -> None:
        super().__init__(*(error["message"] for error in errors), *refusals)
        self.errors = list(errors)
        self.refusals = list(refusals)


class AllProblems(FieldProblems):
    """
    For finding out everything that's wrong without doing anything: also keeps the refusals that
    aren't about a field, which FieldProblems lets through as soon as they're raised. Raises
    ProblemsFound with both.
    """

    def __init__(self) -> None:
        super().__init__()
        self._refusals: list[str] = []

    @contextmanager
    def gathering(self) -> Iterator[None]:
        try:
            with super().gathering():
                yield
        except (NotAllowed, Conflict) as refused:
            self._refusals.append(refused.message)

    def raise_if_any(self) -> None:
        if self._errors or self._refusals:
            raise self.refusal()

    def refusal(self) -> ProblemsFound:
        return ProblemsFound(self._errors, self._refusals)


def required[Value](value: Value | None, field: str, message: str) -> Value:
    """The field's value, refused with the message if it hasn't been given."""

    if value is None:
        raise InvalidFields.one(field, message)
    return value
