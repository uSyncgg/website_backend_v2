from typing import Literal

# event_lifecycle works a listed event's stage out (ADR backend-0008). Only the names are here, for
# the API schemas: core imports those, and event_lifecycle imports core.
ListedStage = Literal["upcoming", "underway", "complete", "cancelled"]
