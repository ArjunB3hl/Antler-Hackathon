"""The single error envelope, and the handlers that render every failure with it.

Every non-2xx body has the shape {"error": {"code": "...", "message": "..."}}.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

log = logging.getLogger("gatehouse.errors")

# Status-to-code mapping for framework errors that carry no code of their own.
_CODES_BY_STATUS = {
    400: "validation_error",
    401: "unauthenticated",
    402: "payment_declined",
    403: "forbidden",
    404: "not_found",
    413: "payload_too_large",
    429: "rate_limited",
}


class ApiError(Exception):
    """An error the application raises deliberately, with its status and code."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = dict(headers) if headers else None


def error_response(
    status_code: int,
    code: str,
    message: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status_code,
        headers=headers,
    )


async def handle_api_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return error_response(exc.status_code, exc.code, exc.message, exc.headers)


async def handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    # An unknown path and a wrong method on a known path both answer 404, never 405.
    if exc.status_code in (404, 405):
        return error_response(404, "not_found", "No route matches this request")
    if exc.status_code >= 500:
        return error_response(exc.status_code, "internal_error", "Internal server error")
    code = _CODES_BY_STATUS.get(exc.status_code, "validation_error")
    return error_response(exc.status_code, code, "Request rejected")


async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    # The stack trace goes to the server log only. The client gets a fixed message.
    log.error(
        "unhandled error on %s %s",
        request.method,
        request.url.path,
        exc_info=exc,
    )
    return error_response(500, "internal_error", "Internal server error")


EXCEPTION_HANDLERS = {
    ApiError: handle_api_error,
    StarletteHTTPException: handle_http_exception,
    Exception: handle_unexpected,
}
