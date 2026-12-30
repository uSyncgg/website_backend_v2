from fastapi import APIRouter, Depends, Request, Response

from app.core.dependencies import LoginClaims, verify_supabase_jwt
from app.core.limiter import STRICT_ADDRESS_SEARCH, limiter
from app.schemas.addresses import AddressMatchesOut, AddressMatchOut, AddressSearchIn
from app.services import address_lookup

router = APIRouter(prefix="/addresses", tags=["Addresses"])


# A POST, so the address someone typed, which can be their home, isn't in the URL that gets logged.
@router.post("/search", response_model=AddressMatchesOut)
@limiter.limit(STRICT_ADDRESS_SEARCH)
async def searchAddresses(
    request: Request,
    response: Response,
    body: AddressSearchIn,
    claims: LoginClaims = Depends(verify_supabase_jwt),
) -> AddressMatchesOut:
    """
    Up to 5 United States matches for an address. No matches means nothing was found, and a 503
    means the search is down. For a find button, not search-as-you-type.
    """

    matches = await address_lookup.search(body.address, address_lookup.HOSTS_COUNTRIES)
    return AddressMatchesOut(matches=[AddressMatchOut.model_validate(match) for match in matches])
