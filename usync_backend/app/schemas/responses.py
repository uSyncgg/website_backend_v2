from pydantic import BaseModel, ConfigDict


class Out(BaseModel):
    """
    Base for response models built from the services' camelCase dicts, sent as they are.
    """

    model_config = ConfigDict(extra="ignore")
