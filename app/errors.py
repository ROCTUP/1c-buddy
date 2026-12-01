import logging

from fastapi.responses import JSONResponse
from .onec_models import ApiError
from .onec_protocol import public_error_status

logger = logging.getLogger(__name__)


def error_response(message: str, err_type: str, status_code: int, code: int | str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": err_type,
                "code": code if code is not None else status_code,
            }
        },
    )


def map_api_error(err: ApiError) -> JSONResponse:
    """Map ApiError to appropriate HTTP response with logging."""
    sc = err.status_code

    # Log API errors at warning level (expected errors from upstream)
    logger.warning("API error: status=%s (%s)", sc, type(err).__name__)

    category = err.data.get("upstream_error_type")
    if category:
        sc = public_error_status(err)
        status = sc if sc is not None and (400 <= sc < 500 or sc == 504) else 502
        return error_response(err.message, category, status, category)
    if sc in (401, 403):
        return error_response(err.message, "authentication_error", 401)
    if sc == 429:
        return error_response(err.message, "rate_limit_exceeded", 429)
    if sc and sc >= 500:
        return error_response(err.message, "bad_gateway", 502)
    return error_response(err.message, "invalid_request_error", 400)


def map_generic_error(err: Exception) -> JSONResponse:
    """Map unexpected exceptions to a generic 500 response."""
    logger.error("Unexpected request error (%s)", type(err).__name__)

    # Avoid leaking internal details to client
    return error_response("Internal server error", "internal_error", 500)
