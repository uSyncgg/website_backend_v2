from fastapi import Request, Response
from fastapi.responses import JSONResponse

from app.core.errors import DomainError, FieldError, InvalidFields


async def domain_error_handler(request: Request, exc: Exception) -> Response:
    """
    Exception handler returning a domain error in the same detail format as the rest of the API.

    ::param request the Request object the error was raised for
    ::param exc the DomainError raised

    ::return a JSON response with the error's status code and its message as the detail, plus each
    field's error when it has them
    """

    # add_exception_handler() types every handler as taking any Exception.
    if not isinstance(exc, DomainError):
        raise exc
    content: dict[str, str | list[FieldError]] = {"detail": exc.message}
    if isinstance(exc, InvalidFields):
        content["errors"] = exc.errors
    return JSONResponse(status_code=exc.status_code, content=content)
