import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from openai import AsyncOpenAI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core.dependencies import (
    LoginClaims,
    get_db,
    get_openai,
    get_supabase,
    optional_supabase_jwt,
    verify_supabase_jwt,
)
from app.core.limiter import MODERATE, STRICT_ACCOUNT_CHANGE, STRICT_USERNAME_CHECK, limiter
from app.schemas.users import (
    MyTeamInviteOut,
    ProfileSummary,
    TeamCreate,
    TeamInviteCreate,
    TeamOut,
    TeamRoleUpdate,
    TeamUpdate,
)
from app.services.teams import (
    cancel_invite,
    create_team,
    delete_team,
    get_team,
    invite_player,
    leave_team,
    my_invites,
    my_teams,
    remove_member,
    respond_to_invite,
    search_players,
    set_member_role,
    update_team,
    update_team_picture,
)

# Teams are owned by one of an account's profiles (an org's teams, or a player's own team).
# Owner-only routes 404 for anyone else. Most writes return the updated team.
router = APIRouter(prefix="/teams", tags=["Teams"])


@router.get("/me", response_model=list[TeamOut])
async def getMyTeams(
    claims: LoginClaims = Depends(verify_supabase_jwt), db: AsyncSession = Depends(get_db)
) -> list[TeamOut]:
    """
    Every team the signed in account owns or plays on.
    """

    return await my_teams(claims["sub"], db)


@router.get("/invites/me", response_model=list[MyTeamInviteOut])
async def getMyInvites(
    claims: LoginClaims = Depends(verify_supabase_jwt), db: AsyncSession = Depends(get_db)
) -> list[MyTeamInviteOut]:
    """
    Pending invites to the signed in user's player profile, with the team each is for.
    """

    return await my_invites(claims["sub"], db)


@router.post("/invites/{invite_id}/accept", response_model=list[MyTeamInviteOut])
@limiter.limit(MODERATE)
async def acceptInvite(
    request: Request,
    response: Response,
    invite_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> list[MyTeamInviteOut]:
    return await respond_to_invite(claims["sub"], invite_id, True, db)


@router.post("/invites/{invite_id}/decline", response_model=list[MyTeamInviteOut])
@limiter.limit(MODERATE)
async def declineInvite(
    request: Request,
    response: Response,
    invite_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> list[MyTeamInviteOut]:
    return await respond_to_invite(claims["sub"], invite_id, False, db)


@router.get("/players/search", response_model=list[ProfileSummary])
@limiter.limit(STRICT_USERNAME_CHECK)
async def searchPlayers(
    request: Request,
    response: Response,
    q: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> list[ProfileSummary]:
    """
    Player profiles matching `q`, for the invite picker.
    """

    return await search_players(q, claims["sub"], db)


@router.post("", response_model=TeamOut)
@limiter.limit(STRICT_ACCOUNT_CHANGE)
async def createTeam(
    request: Request,
    response: Response,
    data: str = Form(...),
    picture: UploadFile | None = File(None),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    supabase: AsyncClient = Depends(get_supabase),
    openai: AsyncOpenAI = Depends(get_openai),
) -> TeamOut:
    """
    Creates a team. `data` is TeamCreate as JSON; `picture` is the optional team image.
    """

    try:
        body = TeamCreate.model_validate_json(data)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors(include_context=False))

    return await create_team(claims["sub"], body, picture, db, supabase, openai)


@router.get("/{team_id}", response_model=TeamOut)
async def getTeam(
    team_id: str,
    claims: LoginClaims | None = Depends(optional_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> TeamOut:
    """
    A team's public page. Signed in, it also says your place on it (and, for its owner, the pending invites).
    """

    return await get_team(team_id, claims["sub"] if claims else None, db)


@router.patch("/{team_id}", response_model=TeamOut)
@limiter.limit(MODERATE)
async def updateTeam(
    request: Request,
    response: Response,
    team_id: str,
    body: TeamUpdate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    openai: AsyncOpenAI = Depends(get_openai),
) -> TeamOut:
    return await update_team(claims["sub"], team_id, body, db, openai)


@router.put("/{team_id}/picture", response_model=TeamOut)
@limiter.limit(STRICT_ACCOUNT_CHANGE)
async def updateTeamPicture(
    request: Request,
    response: Response,
    team_id: str,
    picture: UploadFile = File(...),
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    supabase: AsyncClient = Depends(get_supabase),
    openai: AsyncOpenAI = Depends(get_openai),
) -> TeamOut:
    return await update_team_picture(claims["sub"], team_id, picture, db, supabase, openai)


@router.delete("/{team_id}", status_code=204)
@limiter.limit(MODERATE)
async def deleteTeam(
    request: Request,
    response: Response,
    team_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
    supabase: AsyncClient = Depends(get_supabase),
) -> Response:
    await delete_team(claims["sub"], team_id, db, supabase)

    return Response(status_code=204)


@router.post("/{team_id}/leave", status_code=204)
@limiter.limit(MODERATE)
async def leaveTeam(
    request: Request,
    response: Response,
    team_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await leave_team(claims["sub"], team_id, db)

    return Response(status_code=204)


@router.post("/{team_id}/invites", response_model=TeamOut)
@limiter.limit(MODERATE)
async def invitePlayer(
    request: Request,
    response: Response,
    team_id: str,
    body: TeamInviteCreate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> TeamOut:
    return await invite_player(claims["sub"], team_id, body.username, db)


@router.delete("/{team_id}/invites/{invite_id}", response_model=TeamOut)
@limiter.limit(MODERATE)
async def cancelInvite(
    request: Request,
    response: Response,
    team_id: str,
    invite_id: uuid.UUID,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> TeamOut:
    return await cancel_invite(claims["sub"], team_id, invite_id, db)


@router.patch("/{team_id}/members/{player_id}", response_model=TeamOut)
@limiter.limit(MODERATE)
async def setMemberRole(
    request: Request,
    response: Response,
    team_id: str,
    player_id: str,
    body: TeamRoleUpdate,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> TeamOut:
    return await set_member_role(claims["sub"], team_id, player_id, body.role, db)


@router.delete("/{team_id}/members/{player_id}", response_model=TeamOut)
@limiter.limit(MODERATE)
async def removeMember(
    request: Request,
    response: Response,
    team_id: str,
    player_id: str,
    claims: LoginClaims = Depends(verify_supabase_jwt),
    db: AsyncSession = Depends(get_db),
) -> TeamOut:
    return await remove_member(claims["sub"], team_id, player_id, db)
