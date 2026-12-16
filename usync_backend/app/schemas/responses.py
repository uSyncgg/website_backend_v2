from pydantic import BaseModel, ConfigDict, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema


class Out(BaseModel):
    """
    Base for response models built from the services' camelCase dicts, sent as they are.
    """

    model_config = ConfigDict(extra="ignore")

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        # A field with a default is always sent, so the schema calls it required. Pydantic's own
        # setting for this (json_schema_serialization_defaults_required) also marks the
        # NotRequired keys of a TypedDict field as required, and those can be absent.
        json_schema = handler(core_schema)
        if handler.mode == "serialization":
            model_schema = handler.resolve_ref_schema(json_schema)
            model_schema["required"] = list(model_schema["properties"])
        return json_schema
