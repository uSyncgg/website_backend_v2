from dataclasses import dataclass

# What a host is doing when a shared check refuses them, so its message can say so.


@dataclass(frozen=True)
class Occasion:
    """::param once_funded what to do after adding the funds a guaranteed prize is short of"""

    once_funded: str


@dataclass(frozen=True)
class HostingOccasion(Occasion):
    """
    One where the host also picks who the event is hosted by.

    ::param host_profile_missing shown when they haven't picked a host profile
    ::param host_profile_only shown when what they picked isn't one of their host profiles
    """

    host_profile_missing: str
    host_profile_only: str


OPENING_SIGN_UPS = Occasion(once_funded="open sign-ups")
POSTING = HostingOccasion(
    # Posting only takes the guarantee because it opens sign-ups.
    once_funded=OPENING_SIGN_UPS.once_funded,
    host_profile_missing="Pick a host profile to post this event from.",
    host_profile_only="Post events from a host profile.",
)
CONVERTING = HostingOccasion(
    once_funded="convert the event",
    host_profile_missing="Pick a host profile to convert this event with.",
    host_profile_only="Convert events with a host profile.",
)
