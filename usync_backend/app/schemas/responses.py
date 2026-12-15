from pydantic import BaseModel, ConfigDict


class Out(BaseModel):
    """
    Base for response models built from the services' camelCase dicts, sent as they are.
    """

    # A field with a default is always sent, so the schema calls it required.
    model_config = ConfigDict(extra="ignore", json_schema_serialization_defaults_required=True)
