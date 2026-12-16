from fastapi import Request, Response
from fastapi.responses import JSONResponse

from app.core.errors import DomainError


async def domain_error_handler(request: Request, exc: Exception) -> Response:
    """
    Exception handler returning a domain error in the same detail format as the rest of the API.

    ::param request the Request object the error was raised for
    ::param exc the DomainError raised

    ::return a JSON response with the error's status code and its message as the detail
    """

    # add_exception_handler() types every handler as taking any Exception.
    if not isinstance(exc, DomainError):
        raise exc
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})
