from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar

from pydantic import ConfigDict, ValidationError, model_validator
from pydantic.alias_generators import to_snake

from app.core.errors import FieldProblems
from app.schemas.brackets import CamelModel

# Event forms are checked twice: each field on its own by its type, then all of them together by
# the service. Read here, a value its type refuses becomes one more problem for the service to
# report, instead of hiding the problems it would have found.

# For ReadForm.fields_reporting, when the form comes with the request rather than from a saved draft.
UNUSABLE_VALUE = "The {field} you entered can't be used. Enter it again."


@dataclass(frozen=True)
class ReadForm[Fields: CamelModel]:
    """
    ::param _unusable the keys left out of the fields because their types refuse their values
    """

    _fields: Fields
    _unusable: tuple[str, ...] = ()

    def fields_reporting(self, problems: FieldProblems, message: str) -> Fields:
        """
        The fields, once each value left out is one of the problems.

        ::param message may name the field as {field}
        """

        for key in self._unusable:
            field = to_snake(key).replace("_", " ")
            problems.add_unusable(key, message.format(field=field))
        return self._fields

    def usable_fields(self) -> Fields:
        """The fields, where a value left out doesn't matter."""

        return self._fields


def read_form[Fields: CamelModel](
    kind: type[Fields], form: Mapping[str, object]
) -> ReadForm[Fields]:
    """Raises ValidationError for a key the kind refuses, or something that isn't a form at all."""

    try:
        return ReadForm(kind.model_validate(form))
    except ValidationError as error:
        refused = error.errors()
        if any(not problem["loc"] or problem["type"] == "extra_forbidden" for problem in refused):
            raise
        # One value can break several limits, and a list can break one in each item.
        unusable = tuple(dict.fromkeys(str(problem["loc"][0]) for problem in refused))
        kept = {key: value for key, value in form.items() if key not in unusable}
        return ReadForm(kind.model_validate(kept), unusable)


class RefusesUnknownKeys(CamelModel):
    """
    A form that refuses keys it doesn't know. List it after the fields it's for, so its config
    wins.

    ::param known_fields the same fields, ignoring unknown keys
    """

    model_config = ConfigDict(extra="forbid")

    known_fields: ClassVar[type[CamelModel]]

    @model_validator(mode="before")
    @classmethod
    def refuse_unknown_keys_at_any_depth(cls, sent: object) -> object:
        # The config stops at the form's own keys: the types inside it are shared with
        # POST /brackets, which ignores unknown ones.
        cls.known_fields.model_validate(sent, extra="forbid")
        return sent
