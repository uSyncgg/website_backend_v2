import logging
import re
import unicodedata
import uuid
from datetime import UTC, datetime
from typing import NoReturn

from fastapi import HTTPException, UploadFile
from openai import AsyncOpenAI
from pydantic import ValidationError
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient
from supabase_auth.errors import AuthApiError

from app.core.dependencies import AfterCommit
from app.models.base import Base
from app.models.users import (
    Hosts,
    Organizations,
    Players,
    ProfileLinks,
    Profiles,
    ProfileType,
    UsersParent,
    Venues,
)
from app.schemas.users import (
    HostPublic,
    HostSettings,
    HostUpdate,
    Me,
    OrgPublic,
    OrgSettings,
    OrgUpdate,
    OwnProfileSummary,
    PlayerPublic,
    PlayerSettings,
    PlayerUpdate,
    Profile,
    ProfileIn,
    ProfileSettingsOut,
    ProfileUpdate,
    RegistrationIn,
    RegistrationOut,
    VenueOut,
    VenuePublic,
    VenueSettings,
    VenueUpdate,
)
from app.services import event_deleting, event_drafts, event_images, event_money, proof_pictures
from app.services.account_lock import lock_account_if_any
from app.services.event_files import delete_event_files
from app.services.naming import (
    canonical_username,
    get_own_profile,
    moderate_name,
    new_public_id,
    normalize_username,
    openai_text_moderation,
    profanity_moderation,
    profile_summary,
    split_words,
)
from app.services.pictures import PFP_BUCKET, copy_pfp, process_pfp, remove_pfps, storage_path
from app.services.proof_pictures import PROOF_BUCKET
from app.services.teams import (
    after_profiles_deleted,
    before_profiles_deleted,
    game_ids_for,
    new_team,
    org_teams,
    team_game_rows,
)
from app.services.wallet import check_can_delete_account

logger = logging.getLogger(__name__)

ALLOWED_SYMBOLS = {"_", ".", "-"}
ALLOWED_CHAR_FORMATS = {"‌", "‍"}
MIN_USER_LEN = 4
MAX_USER_LEN = 25
MAX_ORG_NAME_LEN = 40
# Org usernames are their organization name, which can have spaces.
SPACED_USERNAME_TYPES = {"org"}

DetailsUpdate = PlayerUpdate | HostUpdate | VenueUpdate | OrgUpdate

DETAIL_UPDATES: dict[ProfileType, type[DetailsUpdate]] = {
    "player": PlayerUpdate,
    "host": HostUpdate,
    "venue": VenueUpdate,
    "org": OrgUpdate,
}
# Not venues: they have a row per location, replaced as a whole set.
DETAIL_TABLES: dict[ProfileType, type[Players] | type[Hosts] | type[Organizations]] = {
    "player": Players,
    "host": Hosts,
    "org": Organizations,
}
# Orgs run teams and enter events but never post them, so they never host brackets.
# Only host and venue profiles (commission-based admins) can run brackets. See the Terms of Service.
# Venues keep the setting, though they can't post events for now (event_permissions).
NO_BRACKET_HOSTING = {"org", "player"}
GAME_ACCOUNT_LABELS = {
    "battlenet": "Battle.net",
    "activision": "Activision",
    "steam": "Steam",
    "riot": "Riot",
}
LINK_LABELS = {
    "twitch": "Twitch",
    "twitter": "Twitter",
    "youtube": "YouTube",
    "kick": "Kick",
    "discord": "Discord",
    "instagram": "Instagram",
    "cmg": "CMG",
    "gankster": "Gankster",
    "faceit": "FACEIT",
    "battlefy": "Battlefy",
}
_USERNAME_CONFLICT_RE = re.compile(r"\(type, canonical_username\)=\((\w+),")
_LINK_CONFLICT_RE = re.compile(r"\(platform, canonical_handle, account_id\)=\((\w+),")


def _field_error(loc: tuple[str | int, ...], msg: str) -> HTTPException:
    """
    A 422 shaped like FastAPI's own validation errors, so the frontend can point at the field.
    """

    return HTTPException(
        status_code=422, detail=[{"loc": list(loc), "msg": msg, "type": "value_error"}]
    )


def _raise_conflict(e: IntegrityError, action: str, profile_type: str | None = None) -> NoReturn:
    """
    Turns a unique violation from a profile write into a 409 the user can act on. Anything
    unexpected is logged and gets a generic message.
    """

    message = str(e.orig)

    if "uq_profiles_type_canonical_username" in message:
        match = _USERNAME_CONFLICT_RE.search(message)
        taken_type = match.group(1) if match else profile_type
        raise HTTPException(status_code=409, detail=f"That {taken_type} username is taken.")

    if "uq_profiles_account_type" in message:
        raise HTTPException(
            status_code=409,
            detail=f"You already have a {profile_type or 'profile of that'} profile.",
        )

    if "ex_profile_links_claimed" in message:
        match = _LINK_CONFLICT_RE.search(message)
        label = LINK_LABELS.get(match.group(1), "linked") if match else "linked"
        raise HTTPException(
            status_code=409, detail=f"That {label} account is already linked to another user."
        )

    if "uq_teams_owner_canonical_name" in message:
        raise HTTPException(status_code=409, detail="You already have a team with that name.")

    if "users_pkey" in message:
        raise HTTPException(status_code=409, detail="Your profile is already set up.")

    for column, label in GAME_ACCOUNT_LABELS.items():
        if f"players_{column}_key" in message:
            raise HTTPException(
                status_code=409, detail=f"That {label} account is already linked to another player."
            )

    logger.exception("%s failed with unexpected integrity error.", action)
    raise HTTPException(status_code=409, detail=f"{action} conflicts with existing data.")


def _canonical_handle(handle: str) -> str:
    return unicodedata.normalize("NFKC", handle).casefold()


def _build_profile(
    profile: ProfileIn, account_id: str, pfp_url: str | None, game_ids: dict[str, int]
) -> tuple[Profiles, list[Base]]:
    """
    Builds a profiles row and the rows that hang off it (links and the type's details, and an
    org's teams with their games). The profile's id is set here so the child rows can point at
    it before anything is flushed. `game_ids` maps game keys to lookup ids (see _game_ids).
    """

    row = Profiles(
        id=uuid.uuid4(),
        public_id=new_public_id(),
        account_id=account_id,
        type=profile.type,
        username=profile.username,
        canonical_username=canonical_username(profile.username),
        bio=profile.bio,
        profile_picture=pfp_url,
        bracket_hosting=profile.bracket_hosting and profile.type not in NO_BRACKET_HOSTING,
        other_roles=sorted(profile.other_roles) if profile.other_roles is not None else None,
        other_role_detail=profile.other_role_detail,
    )

    children: list[Base] = [
        ProfileLinks(
            profile_id=row.id,
            account_id=account_id,
            platform=platform,
            handle=handle,
            canonical_handle=_canonical_handle(handle),
        )
        for platform, handle in (profile.links or {}).items()
    ]

    if profile.type == "player":
        children.append(
            Players(
                profile_id=row.id,
                first_name=profile.details.first_name,
                last_name=profile.details.last_name,
                phone_number=profile.details.phone_number,
                gender=profile.details.gender,
                date_of_birth=profile.details.date_of_birth,
                country=profile.details.country,
                games=profile.details.interests,
                other_games=profile.details.other_games,
                battlenet=profile.details.battlenet,
                activision=profile.details.activision,
                steam=profile.details.steam,
                riot=profile.details.riot,
            )
        )
    elif profile.type == "host":
        children.append(
            Hosts(
                profile_id=row.id,
                games=profile.details.hosted_games,
                other_games=profile.details.other_hosted_games,
                organization=profile.details.organization,
                host_country=profile.details.host_country,
                event_types=profile.details.event_types,
            )
        )
    elif profile.type == "org":
        children.append(
            Organizations(
                profile_id=row.id,
                # The org's name is its username; one field at sign up.
                organization=profile.username.strip(),
                org_country=profile.details.org_country,
                games=profile.details.games,
                other_games=profile.details.other_games,
                website=profile.details.website,
                contact_email=profile.details.contact_email,
            )
        )
        # Teams picked at sign up (optional). More can be added later from the profile.
        for team_in in profile.details.teams:
            team = new_team(row.id, team_in.name)
            children.append(team)
            children.extend(team_game_rows(team, [game_ids[k] for k in team_in.games]))
    else:
        # Keyed by name since (profile_id, venue_name) is the primary key.
        unique_locations = {v.name: v.location for v in profile.details.locations}
        children.extend(
            Venues(profile_id=row.id, venue_name=name, location=location)
            for name, location in unique_locations.items()
        )

    return row, children


async def _insert_profiles(rows: list[tuple[Profiles, list[Base]]], db: AsyncSession) -> None:
    """
    Profiles are flushed before their child rows so the child foreign keys have something to point at.
    """

    db.add_all([profile for profile, _ in rows])
    await db.flush()
    db.add_all([child for _, children in rows for child in children])
    await db.flush()


def _check_user_restrictions(canonical_username: str, allow_spaces: bool = False) -> None:
    """
    Length and character rules. An org's username is its organization name, so it may also
    hold single spaces between words (and be a little longer).
    """

    if len(canonical_username) < MIN_USER_LEN:
        raise ValueError("Username is too short.")

    if len(canonical_username) > (MAX_ORG_NAME_LEN if allow_spaces else MAX_USER_LEN):
        raise ValueError("Username is too long.")

    if allow_spaces and "  " in canonical_username:
        raise ValueError("Use single spaces between words.")

    combining_run = 0
    for ch in canonical_username:
        cat = unicodedata.category(ch)
        if (
            cat.startswith("L")
            or cat == "Nd"
            or ch in ALLOWED_SYMBOLS
            or (allow_spaces and ch == " ")
        ):
            combining_run = 0
        elif cat.startswith("M"):
            combining_run += 1
            if combining_run > 2:
                raise ValueError("Too many accent marks on one character.")
        else:
            raise ValueError(
                "Names can only contain letters, numbers, spaces and _ . -"
                if allow_spaces
                else "Usernames can only contain letters, numbers, and _ . -"
            )


def _check_display_chars(username: str) -> None:
    for ch in unicodedata.normalize("NFKC", username.strip()):
        if unicodedata.category(ch) == "Cf" and ch not in ALLOWED_CHAR_FORMATS:
            raise ValueError("Username contains invisible or formatting characters.")


def _check_picture_files(
    profiles: list[ProfileIn], files: dict[str, UploadFile | None], field: str
) -> dict[str, UploadFile]:
    """
    Every profile set to "upload" has a file, and no file is sent that nothing will use.
    `field` formats the form field name for errors, e.g. "profile_picture_{type}". Returns the
    file of each profile type set to "upload".
    """

    types = {p.type for p in profiles}
    uploads: dict[str, UploadFile] = {}

    for profile in profiles:
        file = files.get(profile.type)

        if profile.picture == "upload":
            if file is None:
                raise _field_error(
                    ("body", field.format(type=profile.type)),
                    "Upload a picture or choose another picture option.",
                )

            uploads[profile.type] = file
        elif file is not None:
            raise _field_error(
                ("body", field.format(type=profile.type)),
                "A picture was sent but this profile isn't set to upload one.",
            )

    for profile_type, file in files.items():
        if file is not None and profile_type not in types:
            raise _field_error(
                ("body", field.format(type=profile_type)),
                "A picture was sent for a profile that isn't being created.",
            )

    return uploads


async def validate_username(
    username: str, openai: AsyncOpenAI, loc: tuple[str | int, ...], profile_type: str | None = None
) -> None:
    """
    The format and moderation rules for a new username. Doesn't touch the database, so it can
    run (including the OpenAI call) without holding a connection.
    """

    normalized = normalize_username(username)
    split = split_words(normalized)
    canonical = canonical_username(username)

    try:
        _check_user_restrictions(canonical, profile_type in SPACED_USERNAME_TYPES)
        _check_display_chars(username)
        profanity_moderation(normalized, split)
        await openai_text_moderation([normalized, split], openai)
    except ValueError as e:
        raise _field_error(loc, str(e))


async def _game_ids(profiles: list[ProfileIn], db: AsyncSession) -> dict[str, int]:
    """
    {game key: lookup id} for every game the org teams in these profiles play (422 if unknown).
    """

    keys = sorted(
        {k for p in profiles if p.type == "org" for t in p.details.teams for k in t.games}
    )
    return dict(zip(keys, await game_ids_for(keys, db))) if keys else {}


async def _moderate_team_names(profile: ProfileIn, openai: AsyncOpenAI) -> None:
    """
    An org can name its teams at sign up; those names get the same moderation as any team name.
    """

    if profile.type == "org":
        for team in profile.details.teams:
            await moderate_name(team.name, openai, "team name")


async def check_username_available(
    username: str, profile_type: ProfileType, db: AsyncSession, loc: tuple[str | int, ...]
) -> None:
    """
    409 if another profile of the same type has this name. A player and a host can share one.
    The unique constraint is the real guard; this gives a friendly error before any uploads.
    """

    result = await db.execute(
        select(Profiles.id)
        .where(Profiles.type == profile_type)
        .where(Profiles.canonical_username == canonical_username(username))
    )

    if result.first() is not None:
        raise HTTPException(status_code=409, detail=f"That {profile_type} username is taken.")


async def check_valid_username(
    username: str,
    profile_type: ProfileType,
    db: AsyncSession,
    openai: AsyncOpenAI,
    loc: tuple[str | int, ...],
) -> None:
    """
    Full check used by the sign up form's live username field.
    """

    await validate_username(username, openai, loc, profile_type)
    await check_username_available(username, profile_type, db, loc)


async def handle_registration(
    payload: RegistrationIn,
    files: dict[str, UploadFile | None],
    email: str,
    user_id: str,
    db: AsyncSession,
    supabase: AsyncClient,
    openai: AsyncOpenAI,
) -> RegistrationOut:
    """
    Creates the account's users row and one profile per entry, then points the account at its
    chosen default. Database checks run first and the connection is released before the slow
    outside calls (username moderation, picture moderation and uploads); everything is then
    written in one transaction, and uploaded pictures are removed if that fails.
    """

    uploads = _check_picture_files(payload.profiles, files, "profile_picture_{type}")

    existing = await db.execute(select(UsersParent.id).where(UsersParent.id == user_id))

    if existing.first() is not None:
        raise HTTPException(status_code=409, detail="Your profile is already set up.")

    for i, profile in enumerate(payload.profiles):
        await check_username_available(
            profile.username, profile.type, db, ("body", "profiles", i, "username")
        )

    game_ids = await _game_ids(payload.profiles, db)

    # Release the connection before the outside calls below.
    await db.rollback()

    for i, profile in enumerate(payload.profiles):
        await validate_username(
            profile.username, openai, ("body", "profiles", i, "username"), profile.type
        )
        await _moderate_team_names(profile, openai)

    urls, paths = await _prepare_pictures(payload, uploads, supabase, user_id, openai)

    try:
        user = UsersParent(
            id=user_id,
            email=email,
            tos_version=payload.tos_version,
            tos_accepted_at=datetime.now(UTC),
        )
        db.add(user)
        await db.flush()

        rows = [_build_profile(p, user_id, urls.get(p.type), game_ids) for p in payload.profiles]
        await _insert_profiles(rows, db)

        user.default_profile_id = next(
            row.id for row, _ in rows if row.type == payload.default_profile
        )
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        await remove_pfps(paths, supabase)
        _raise_conflict(e, "Registration")
    except Exception:
        await db.rollback()
        await remove_pfps(paths, supabase)
        raise

    return RegistrationOut(message="Sign up form successfully submitted!")


async def _prepare_pictures(
    payload: RegistrationIn,
    uploads: dict[str, UploadFile],
    supabase: AsyncClient,
    user_id: str,
    openai: AsyncOpenAI,
) -> tuple[dict[str, str], list[str]]:
    """
    Processes sign up pictures: the default profile's first (its copies depend on it), then the
    other uploads, then copies of the default. Returns each profile type's URL and every stored
    path, so the caller can clean up. If one fails, the ones already stored are removed.
    """

    order = sorted(
        payload.profiles,
        key=lambda p: (p.type != payload.default_profile, p.picture == "copy_default"),
    )
    urls: dict[str, str] = {}
    paths: dict[str, str] = {}

    try:
        for profile in order:
            if profile.picture == "upload":
                urls[profile.type], paths[profile.type] = await process_pfp(
                    uploads[profile.type], supabase, user_id, openai
                )
            elif profile.picture == "copy_default":
                urls[profile.type], paths[profile.type] = await copy_pfp(
                    paths[payload.default_profile], supabase, user_id
                )
    except Exception:
        await remove_pfps(list(paths.values()), supabase)
        raise

    return urls, list(paths.values())


async def _get_user(user_id: str, db: AsyncSession) -> UsersParent:
    """
    Loads the signed in user's users row, or raises a 404 if their profile doesn't exist.
    """

    result = await db.execute(select(UsersParent).where(UsersParent.id == user_id))
    user = result.scalars().first()

    if not user:
        raise HTTPException(status_code=404, detail="Profile not found.")

    return user


async def _account_profiles(account_id: uuid.UUID | str, db: AsyncSession) -> list[Profiles]:
    result = await db.execute(
        select(Profiles)
        .where(Profiles.account_id == account_id)
        .order_by(Profiles.created_at, Profiles.type)
    )

    return list(result.scalars().all())


async def _links(profile_id: uuid.UUID, db: AsyncSession) -> dict[str, str]:
    result = await db.execute(select(ProfileLinks).where(ProfileLinks.profile_id == profile_id))

    return {link.platform: link.handle for link in result.scalars().all()}


async def _locations(profile_id: uuid.UUID, db: AsyncSession) -> list[VenueOut]:
    result = await db.execute(
        select(Venues).where(Venues.profile_id == profile_id).order_by(Venues.venue_name)
    )

    return [VenueOut(name=v.venue_name, location=v.location) for v in result.scalars().all()]


def _without_other(games: list[str] | None) -> list[str]:
    return [g for g in (games or []) if g != "Other"]


def _own_profile_summary(profile: Profiles) -> OwnProfileSummary:
    return OwnProfileSummary(
        **profile_summary(profile).model_dump(), bracket_hosting=profile.bracket_hosting
    )


async def get_me(user_id: str, db: AsyncSession) -> Me:
    """
    The navbar's data: the default profile plus every profile on the account for the view
    switcher. 404 if sign up hasn't been completed.
    """

    result = await db.execute(select(UsersParent).where(UsersParent.id == user_id))
    user = result.scalars().first()

    if not user:
        raise HTTPException(status_code=404, detail="Profile not completed.")

    profiles = await _account_profiles(user_id, db)
    default = next(
        (
            _own_profile_summary(profile)
            for profile in profiles
            if profile.id == user.default_profile_id
        ),
        None,
    )

    return Me(
        verified=user.verified,
        default_profile=default,
        profiles=[_own_profile_summary(profile) for profile in profiles],
    )


async def get_profile(public_id: str, db: AsyncSession) -> Profile:
    """
    A public profile page by its public_id. Only this profile's details are loaded; the
    account's other profiles come from the profiles table alone, for the view switcher.
    """

    result = await db.execute(
        select(Profiles, UsersParent.verified)
        .join(UsersParent, UsersParent.id == Profiles.account_id)
        .where(Profiles.public_id == public_id)
    )
    row = result.first()

    if not row:
        raise HTTPException(status_code=404, detail="User does not exist.")

    profile, verified = row
    details: PlayerPublic | HostPublic | VenuePublic | OrgPublic

    if profile.type == "player":
        player = (
            (await db.execute(select(Players).where(Players.profile_id == profile.id)))
            .scalars()
            .first()
        )
        details = PlayerPublic(games=_without_other(player.games if player else None))
    elif profile.type == "host":
        host = (
            (await db.execute(select(Hosts).where(Hosts.profile_id == profile.id))).scalars().one()
        )
        details = HostPublic(
            organization=host.organization,
            hosted_games=_without_other(host.games),
            event_types=host.event_types or [],
        )
    elif profile.type == "org":
        org = (
            (await db.execute(select(Organizations).where(Organizations.profile_id == profile.id)))
            .scalars()
            .one()
        )
        details = OrgPublic(
            organization=org.organization,
            verified=org.verified,
            games=_without_other(org.games),
            website=org.website,
            contact_email=org.contact_email,
            teams=await org_teams(profile.id, db, include_invites=False),
        )
    else:
        details = VenuePublic(locations=await _locations(profile.id, db))

    others = [
        profile_summary(p)
        for p in await _account_profiles(profile.account_id, db)
        if p.id != profile.id
    ]

    return Profile(
        public_id=profile.public_id,
        type=profile.type,
        username=profile.username,
        verified=verified,
        bio=profile.bio,
        profile_picture=profile.profile_picture,
        other_roles=profile.other_roles or set(),
        other_role_detail=profile.other_role_detail,
        links=await _links(profile.id, db),
        details=details,
        others=others,
    )


async def get_profile_settings(
    user_id: str, profile_type: ProfileType, db: AsyncSession
) -> ProfileSettingsOut:
    """
    Everything the owner can edit on one of their profiles.
    """

    result = await db.execute(
        select(Profiles, UsersParent.verified, UsersParent.default_profile_id)
        .join(UsersParent, UsersParent.id == Profiles.account_id)
        .where(Profiles.account_id == user_id)
        .where(Profiles.type == profile_type)
    )
    row = result.first()

    if not row:
        raise HTTPException(status_code=404, detail=f"You don't have a {profile_type} profile.")

    profile, verified, default_profile_id = row
    details: PlayerSettings | HostSettings | VenueSettings | OrgSettings

    if profile_type == "player":
        player = (
            (await db.execute(select(Players).where(Players.profile_id == profile.id)))
            .scalars()
            .one()
        )
        details = PlayerSettings(
            first_name=player.first_name,
            last_name=player.last_name,
            phone_number=player.phone_number,
            gender=player.gender,
            date_of_birth=player.date_of_birth,
            country=player.country,
            interests=player.games or [],
            other_games=player.other_games,
            battlenet=player.battlenet,
            activision=player.activision,
            steam=player.steam,
            riot=player.riot,
        )
    elif profile_type == "host":
        host = (
            (await db.execute(select(Hosts).where(Hosts.profile_id == profile.id))).scalars().one()
        )
        details = HostSettings(
            organization=host.organization,
            hosted_games=host.games or [],
            other_hosted_games=host.other_games,
            host_country=host.host_country,
            event_types=host.event_types or [],
        )
    elif profile_type == "org":
        org = (
            (await db.execute(select(Organizations).where(Organizations.profile_id == profile.id)))
            .scalars()
            .one()
        )
        details = OrgSettings(
            organization=org.organization,
            verified=org.verified,
            org_country=org.org_country,
            games=org.games or [],
            other_games=org.other_games,
            website=org.website,
            contact_email=org.contact_email,
        )
    else:
        details = VenueSettings(locations=await _locations(profile.id, db))

    return ProfileSettingsOut(
        public_id=profile.public_id,
        type=profile.type,
        username=profile.username,
        verified=verified,
        is_default=profile.id == default_profile_id,
        bio=profile.bio,
        profile_picture=profile.profile_picture,
        bracket_hosting=profile.bracket_hosting,
        other_roles=profile.other_roles or set(),
        other_role_detail=profile.other_role_detail,
        links=await _links(profile.id, db),
        details=details,
    )


async def add_profile(
    user_id: str,
    profile: ProfileIn,
    file: UploadFile | None,
    db: AsyncSession,
    supabase: AsyncClient,
    openai: AsyncOpenAI,
) -> ProfileSettingsOut:
    """
    Adds a new profile type to an existing account (e.g. a player who starts hosting). It gets
    its own username, so nothing about the account's other profiles changes. Same order as sign
    up: database checks, release the connection, outside calls, then one write.
    """

    uploads = _check_picture_files([profile], {profile.type: file}, "profile_picture")

    user = await _get_user(user_id, db)

    existing = await db.execute(
        select(Profiles.id)
        .where(Profiles.account_id == user_id)
        .where(Profiles.type == profile.type)
    )

    if existing.first() is not None:
        raise HTTPException(status_code=409, detail=f"You already have a {profile.type} profile.")

    await check_username_available(profile.username, profile.type, db, ("body", "username"))
    game_ids = await _game_ids([profile], db)

    default_path = None

    if profile.picture == "copy_default":
        result = await db.execute(
            select(Profiles.profile_picture).where(Profiles.id == user.default_profile_id)
        )
        default_picture = result.scalar_one_or_none()

        default_path = storage_path(default_picture) if default_picture else None

        if not default_path:
            raise _field_error(("body", "picture"), "Your default profile has no picture to copy.")

    # Release the connection before the outside calls below.
    await db.rollback()

    await validate_username(profile.username, openai, ("body", "username"), profile.type)
    await _moderate_team_names(profile, openai)

    pfp_url = None
    pfp_path = None

    if profile.picture == "upload":
        pfp_url, pfp_path = await process_pfp(uploads[profile.type], supabase, user_id, openai)
    elif default_path:
        pfp_url, pfp_path = await copy_pfp(default_path, supabase, user_id)

    paths = [pfp_path] if pfp_path else []

    try:
        await _insert_profiles([_build_profile(profile, user_id, pfp_url, game_ids)], db)
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        await remove_pfps(paths, supabase)
        _raise_conflict(e, "Adding the profile", profile.type)
    except Exception:
        await db.rollback()
        await remove_pfps(paths, supabase)
        raise

    return await get_profile_settings(user_id, profile.type, db)


async def _apply_profile_changes(
    user_id: str,
    profile_id: uuid.UUID,
    profile_type: ProfileType,
    payload: dict[str, str | bool | list[str] | None],
    links: dict[str, str] | None,
    details: DetailsUpdate | None,
    db: AsyncSession,
) -> None:
    """
    The writes behind update_profile, without committing.
    """

    if payload:
        await db.execute(update(Profiles).where(Profiles.id == profile_id).values(**payload))

    if links is not None:
        await db.execute(delete(ProfileLinks).where(ProfileLinks.profile_id == profile_id))

        if links:
            await db.execute(
                insert(ProfileLinks),
                [
                    {
                        "profile_id": profile_id,
                        "account_id": user_id,
                        "platform": platform,
                        "handle": handle,
                        "canonical_handle": _canonical_handle(handle),
                    }
                    for platform, handle in links.items()
                ],
            )

    if isinstance(details, VenueUpdate):
        if details.locations:
            # Keyed by name since (profile_id, venue_name) is the primary key.
            unique_locations = {v.name: v.location for v in details.locations}

            await db.execute(delete(Venues).where(Venues.profile_id == profile_id))
            await db.execute(
                insert(Venues),
                [
                    {"profile_id": profile_id, "venue_name": name, "location": location}
                    for name, location in unique_locations.items()
                ],
            )
    elif details is not None:
        details_values = details.model_dump(exclude_unset=True, by_alias=True)

        if details_values:
            table = DETAIL_TABLES[profile_type]
            await db.execute(
                update(table).where(table.profile_id == profile_id).values(**details_values)
            )


async def update_profile(
    user_id: str, profile_type: ProfileType, changes: ProfileUpdate, db: AsyncSession
) -> ProfileSettingsOut:
    """
    Partially updates one of the user's profiles. Links and venue locations, when sent, are
    replaced as a whole set. Everything is written in one transaction.
    """

    payload = changes.model_dump(exclude_unset=True)
    links = payload.pop("links", None)
    details_in = payload.pop("details", None)
    details: DetailsUpdate | None = None

    if details_in is not None:
        try:
            details = DETAIL_UPDATES[profile_type].model_validate(details_in)
        except ValidationError as e:
            raise HTTPException(
                status_code=422,
                detail=[
                    {**err, "loc": ["body", "details", *err["loc"]]}
                    for err in e.errors(include_context=False, include_url=False)
                ],
            )

    if profile_type in NO_BRACKET_HOSTING and payload.get("bracket_hosting"):
        raise _field_error(
            ("body", "bracket_hosting"),
            "Players and organizations can't host brackets. Use a host profile to post events.",
        )

    profile = await get_own_profile(user_id, profile_type, db)
    profile_id = profile.id

    # Constraints are checked as each statement runs, so the writes sit inside the try too.
    try:
        await _apply_profile_changes(user_id, profile_id, profile_type, payload, links, details, db)
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        _raise_conflict(e, "Profile update", profile_type)

    return await get_profile_settings(user_id, profile_type, db)


async def update_profile_picture(
    user_id: str,
    profile_type: ProfileType,
    file: UploadFile,
    db: AsyncSession,
    supabase: AsyncClient,
    openai: AsyncOpenAI,
) -> ProfileSettingsOut:
    """
    Replaces one profile's picture. The connection is released during moderation and upload.
    The new file is saved before the old one is removed, so a failure part way through never
    leaves the profile without a picture.
    """

    profile = await get_own_profile(user_id, profile_type, db)
    profile_id = profile.id
    old_url = profile.profile_picture

    # Release the connection before the outside calls below.
    await db.rollback()

    pfp_url, pfp_path = await process_pfp(file, supabase, user_id, openai)

    try:
        await db.execute(
            update(Profiles).where(Profiles.id == profile_id).values(profile_picture=pfp_url)
        )
        await db.commit()
    except Exception:
        await db.rollback()
        await remove_pfps([pfp_path], supabase)
        raise

    old_path = storage_path(old_url) if old_url else None

    if old_path and old_path != pfp_path:
        try:
            await supabase.storage.from_("profile_pictures").remove([old_path])
        except Exception:
            logger.exception("Failed to remove old profile picture %s", old_path)

    return await get_profile_settings(user_id, profile_type, db)


async def change_username(
    user_id: str, profile_type: ProfileType, username: str, db: AsyncSession, openai: AsyncOpenAI
) -> ProfileSettingsOut:
    """
    Renames one of the user's profiles; the others keep their names. A change that only differs
    in casing skips the length and moderation rules the name already passed, and only rechecks
    for invisible characters. Otherwise the full sign up rules apply, with the connection
    released during the moderation call.
    """

    profile = await get_own_profile(user_id, profile_type, db)
    profile_id = profile.id
    canonical = canonical_username(username)
    loc = ("body", "username")

    if canonical == profile.canonical_username:
        try:
            _check_display_chars(username)
        except ValueError as e:
            raise _field_error(loc, str(e))
    else:
        await check_username_available(username, profile_type, db, loc)

        # Release the connection before the moderation call.
        await db.rollback()

        await validate_username(username, openai, loc, profile_type)

    try:
        await db.execute(
            update(Profiles)
            .where(Profiles.id == profile_id)
            .values(username=username.strip(), canonical_username=canonical)
        )
        # An org's name is its username, so renaming one renames the other.
        if profile_type == "org":
            await db.execute(
                update(Organizations)
                .where(Organizations.profile_id == profile_id)
                .values(organization=username.strip())
            )
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        _raise_conflict(e, "Username change", profile_type)

    return await get_profile_settings(user_id, profile_type, db)


async def set_default_profile(user_id: str, profile_type: ProfileType, db: AsyncSession) -> Me:
    """
    Makes one of the user's profiles their default (navbar picture and name, first view).
    """

    profile = await get_own_profile(user_id, profile_type, db)

    await db.execute(
        update(UsersParent).where(UsersParent.id == user_id).values(default_profile_id=profile.id)
    )
    await db.commit()

    return await get_me(user_id, db)


async def delete_profile(
    user_id: str, profile_type: ProfileType, db: AsyncSession, after_commit: AfterCommit
) -> Me:
    """
    Deletes one of the user's profiles. Removing the profiles row cascades to its players/hosts/
    venues/organizations details, links and comp site accounts. The account's only profile can't be deleted
    (409, delete the account instead). If it was the default, the oldest remaining profile
    becomes the default first, since the default_profile FK won't let it point at a deleted row.
    """

    # So two deletes at once can't both pass the "not the last profile" check and leave the account
    # with no profiles, and no event is published from the profile meanwhile.
    user = await lock_account_if_any(uuid.UUID(user_id), db)

    if not user:
        raise HTTPException(status_code=404, detail="Profile not found.")

    profile = await get_own_profile(user_id, profile_type, db)
    remaining = [p for p in await _account_profiles(user_id, db) if p.id != profile.id]

    if not remaining:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="You can't delete your only profile. Delete your account instead.",
        )

    if user.default_profile_id == profile.id:
        # _account_profiles is ordered oldest first.
        await db.execute(
            update(UsersParent)
            .where(UsersParent.id == user_id)
            .values(default_profile_id=remaining[0].id)
        )

    pfp_path = storage_path(profile.profile_picture) if profile.profile_picture else None

    # Events: not while it hosts an unfinished one or plays in a live one with prize money. (Entry
    # fees it paid as Each Pays Own in upcoming events are refunded to the account's wallet by
    # sync_team.)
    leaving = await event_deleting.lock_events_left_by(user_id, profile.id, db)
    await event_money.check_players_can_go({profile.id}, db)
    event_files = await event_deleting.delete_or_disown(user_id, profile.id, leaving, db)

    # Teams it owns pass to another player instead of being deleted with it.
    teams_losing_a_member = await before_profiles_deleted({profile.id}, db)
    await db.execute(
        delete(Profiles).where(Profiles.id == profile.id).where(Profiles.account_id == user_id)
    )
    await after_profiles_deleted(teams_losing_a_member, db)
    await db.commit()
    after_commit.listing_caches.clear()

    # After the commit, so a failed delete never leaves a profile without its picture.
    await remove_pfps([pfp_path] if pfp_path else [], after_commit.supabase)
    await delete_event_files(event_files, after_commit.supabase)

    return await get_me(user_id, db)


async def delete_account(user_id: str, db: AsyncSession, after_commit: AfterCommit) -> None:
    """
    Deletes the user's app data and the files of the events, Draft Events and Event Claims that go
    with it, then their Supabase auth user, then their other stored files.
    The FK rules on users.id cascade to the user's own rows and null out shared event data.
    App data goes first so a failure never leaves a public profile nobody can log into.
    Every step is safe to retry: a missing users row just deletes nothing.
    """

    # So no event is published meanwhile, to be left up without an owner. It's already gone when an
    # earlier attempt stopped after the commit below.
    await lock_account_if_any(uuid.UUID(user_id), db)

    # Money first: a wallet that isn't empty (or is frozen) blocks deletion, and so do unfinished
    # events it owns, live events with prize money it plays in and entry fees it has paid.
    await check_can_delete_account(user_id, db)
    leaving = await event_deleting.lock_events_left_by(user_id, None, db)
    await event_money.check_account_can_go(user_id, db)

    event_files = await event_deleting.delete_or_disown(user_id, None, leaving, db)

    # Teams the account owns pass to another player instead of being deleted with it.
    profile_ids = set(
        (await db.execute(select(Profiles.id).where(Profiles.account_id == user_id)))
        .scalars()
        .all()
    )
    teams_losing_a_member = await before_profiles_deleted(profile_ids, db)
    own_proofs = await proof_pictures.of_account(uuid.UUID(user_id), db)
    draft_files = await event_drafts.delete_all(uuid.UUID(user_id), db)
    await db.execute(delete(UsersParent).where(UsersParent.id == user_id))
    await after_profiles_deleted(teams_losing_a_member, db)
    await db.commit()
    after_commit.listing_caches.clear()
    supabase = after_commit.supabase
    # Before the steps below, which can fail: a retry would no longer know of these files.
    await delete_event_files(event_files, supabase)
    await event_images.delete_files(draft_files, supabase)
    await proof_pictures.delete_pictures(own_proofs, supabase)

    try:
        await supabase.auth.admin.delete_user(user_id)
    except AuthApiError as e:
        # 404 means an earlier attempt already removed the auth user.
        if e.status != 404:
            logger.exception("Failed to delete auth user %s", user_id)
            raise HTTPException(
                status_code=500, detail="Could not finish deleting your account. Please try again."
            )
    except Exception:
        logger.exception("Failed to delete auth user %s", user_id)
        raise HTTPException(
            status_code=500, detail="Could not finish deleting your account. Please try again."
        )

    # Each bucket keeps a user's files under a <user_id>/ folder.
    for bucket in (PFP_BUCKET, PROOF_BUCKET):
        try:
            files = await supabase.storage.from_(bucket).list(user_id)
            paths = [f"{user_id}/{f['name']}" for f in files]

            if paths:
                await supabase.storage.from_(bucket).remove(paths)
        except Exception:
            logger.exception(
                "Failed to remove stored %s files for deleted user %s", bucket, user_id
            )
