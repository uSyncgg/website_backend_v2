from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from openai import AsyncOpenAI
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core.dependencies import (
    AfterCommit,
    LoginClaims,
    get_after_commit,
    get_db,
    get_openai,
    get_supabase,
    verify_supabase_jwt,
)
from app.core.limiter import (
    MODERATE,
    STRICT_ACCOUNT_CHANGE,
    STRICT_ACCOUNT_DELETE,
    STRICT_REGISTER,
    STRICT_USERNAME_CHECK,
    limiter,
)
from app.models.users import ProfileType
from app.schemas.users import (
    DefaultProfileUpdate,
    Me,
    Profile,
    ProfileIn,
    ProfileSettingsOut,
    ProfileUpdate,
    RegistrationIn,
    RegistrationOut,
    UsernameUpdate,
)
from app.services.users import (
    add_profile,
    change_username,
    check_valid_username,
    delete_account,
    delete_profile,
    get_me,
    get_profile,
    get_profile_settings,
    handle_registration,
    set_default_profile,
    update_profile,
    update_profile_picture,
)

router = APIRouter(prefix="/users", tags=["Users"])

_profile_in: TypeAdapter[ProfileIn] = TypeAdapter(ProfileIn)


@router.post("/register", response_model=RegistrationOut)
@limiter.limit(STRICT_REGISTER)
async def registerUser(
    request: Request,
    response: Response,
    data: str = Form(...),
    profile_picture_player: UploadFile | None = File(None),
    profile_picture_host: UploadFile | None = File(None),
    profile_picture_venue: UploadFile | None = File(None),
    profile_picture_org: UploadFile | None = File(None),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    supabase: AsyncClient = Depends(get_supabase),
    openai: AsyncOpenAI = Depends(get_openai),
) -> RegistrationOut:
    """
    Creates the signed in user's account and one profile per entry in `data`. Each profile set
    to upload a picture sends it as profile_picture_<type>.
    """

    try:
        payload = RegistrationIn.model_validate_json(data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors(include_context=False))

    files = {
        "player": profile_picture_player,
        "host": profile_picture_host,
        "venue": profile_picture_venue,
        "org": profile_picture_org,
    }

    return await handle_registration(
        payload, files, claims["email"], claims["sub"], db, supabase, openai
    )


@router.get("/me", response_model=Me)
async def getMe(
    claims: LoginClaims = Depends(verify_supabase_jwt), db: AsyncSession = Depends(get_db)
) -> Me:
    """
    Returns the signed in user's default profile and all their profiles, or a 404 if sign up isn't complete.
    """

    return await get_me(claims["sub"], db)


@router.get("/check/{username}")
@limiter.limit(STRICT_USERNAME_CHECK)
async def checkUsername(
    request: Request,
    response: Response,
    username: str,
    type: ProfileType,
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
) -> None:
    """
    Checks a username against the rules and against other profiles of the same type.
    """

    return await check_valid_username(username, type, db, openai, ("path", "username"))


@router.get("/profiles/{public_id}", response_model=Profile)
async def getProfile(public_id: str, db: AsyncSession = Depends(get_db)) -> Profile:
    """
    Returns a public profile and a list of the account's other profiles to switch to.
    """

    return await get_profile(public_id, db)


@router.get("/me/profiles/{profile_type}", response_model=ProfileSettingsOut)
async def getProfileSettings(
    profile_type: ProfileType,
    db: AsyncSession = Depends(get_db),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> ProfileSettingsOut:
    """
    Returns everything the signed in user can edit on one of their profiles.
    """

    return await get_profile_settings(claims["sub"], profile_type, db)


@router.post("/me/profiles", response_model=ProfileSettingsOut)
@limiter.limit(STRICT_ACCOUNT_CHANGE)
async def addProfile(
    request: Request,
    response: Response,
    data: str = Form(...),
    profile_picture: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    supabase: AsyncClient = Depends(get_supabase),
    openai: AsyncOpenAI = Depends(get_openai),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> ProfileSettingsOut:
    """
    Adds a profile of a new type (player, host, venue or org) to the signed in user's account.
    409 if they already have one of that type or the username is taken.
    """

    try:
        profile = _profile_in.validate_json(data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors(include_context=False))

    return await add_profile(claims["sub"], profile, profile_picture, db, supabase, openai)


@router.patch("/me/profiles/{profile_type}", response_model=ProfileSettingsOut)
@limiter.limit(MODERATE)
async def updateProfile(
    request: Request,
    response: Response,
    profile_type: ProfileType,
    changes: ProfileUpdate,
    db: AsyncSession = Depends(get_db),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> ProfileSettingsOut:
    """
    Partially updates one of the signed in user's profiles. 404 if they don't have that type.
    """

    return await update_profile(claims["sub"], profile_type, changes, db)


@router.patch("/me/profiles/{profile_type}/username", response_model=ProfileSettingsOut)
@limiter.limit(STRICT_ACCOUNT_CHANGE)
async def updateUsername(
    request: Request,
    response: Response,
    profile_type: ProfileType,
    body: UsernameUpdate,
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> ProfileSettingsOut:
    """
    Renames one of the signed in user's profiles, using the same rules as sign up.
    """

    return await change_username(claims["sub"], profile_type, body.username, db, openai)


@router.put("/me/profiles/{profile_type}/profile-picture", response_model=ProfileSettingsOut)
@limiter.limit(STRICT_ACCOUNT_CHANGE)
async def updateProfilePicture(
    request: Request,
    response: Response,
    profile_type: ProfileType,
    profile_picture: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    supabase: AsyncClient = Depends(get_supabase),
    openai: AsyncOpenAI = Depends(get_openai),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> ProfileSettingsOut:
    """
    Replaces one of the signed in user's profile pictures.
    """

    return await update_profile_picture(
        claims["sub"], profile_type, profile_picture, db, supabase, openai
    )


@router.patch("/me/default-profile", response_model=Me)
@limiter.limit(MODERATE)
async def updateDefaultProfile(
    request: Request,
    response: Response,
    body: DefaultProfileUpdate,
    db: AsyncSession = Depends(get_db),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> Me:
    """
    Sets which of the signed in user's profiles is their default.
    """

    return await set_default_profile(claims["sub"], body.type, db)


@router.delete("/me/profiles/{profile_type}", response_model=Me)
@limiter.limit(MODERATE)
async def deleteProfile(
    request: Request,
    response: Response,
    profile_type: ProfileType,
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> Me:
    """
    Deletes one of the signed in user's profiles and returns the updated /me. 404 if they don't
    have that type, 409 if it's their only profile. Deleting the default promotes the oldest remaining profile.
    """

    return await delete_profile(claims["sub"], profile_type, db, after_commit)


@router.delete("/me", status_code=204)
@limiter.limit(STRICT_ACCOUNT_DELETE)
async def deleteAccount(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    after_commit: AfterCommit = Depends(get_after_commit),
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> Response:
    """
    Permanently deletes the signed in user's account: app data, Supabase auth user and stored files.
    """

    await delete_account(claims["sub"], db, after_commit)

    return Response(status_code=204)
