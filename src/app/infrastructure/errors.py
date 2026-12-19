"""The errors of entitycore and storage answers (shared by the entitycore and range adapters)."""

from http import HTTPStatus

from app.domain.errors import DomainError, ErrorCode


def refused(status: int, not_found: ErrorCode, what: str) -> DomainError:
    """The error of a non-2xx entitycore answer.

    Examples:
        >>> refused(404, ErrorCode.AssetNotFound, "Asset").code.value
        'ASSET_NOT_FOUND'
        >>> refused(503, ErrorCode.AssetNotFound, "Asset").code.value
        'ENTITYCORE_UNAVAILABLE'
    """
    table: dict[int, tuple[ErrorCode, str]] = {
        HTTPStatus.UNAUTHORIZED: (ErrorCode.Unauthenticated, "The token was refused"),
        HTTPStatus.FORBIDDEN: (ErrorCode.Forbidden, f"{what} may not be read"),
        HTTPStatus.NOT_FOUND: (not_found, f"{what} not found or not readable"),
        HTTPStatus.CONFLICT: (ErrorCode.AssetNotReady, f"{what} is still being uploaded"),
        HTTPStatus.BAD_REQUEST: (ErrorCode.BadUserInput, "entitycore refused the request"),
        HTTPStatus.UNPROCESSABLE_ENTITY: (ErrorCode.BadUserInput, "entitycore refused the request"),
    }
    code, message = table.get(
        status, (ErrorCode.EntitycoreUnavailable, "entitycore is not available")
    )
    return DomainError(code, message, upstream_status=status)


def unavailable(_: Exception) -> DomainError:
    """A network failure or an answer this adapter cannot read."""
    return DomainError(ErrorCode.EntitycoreUnavailable, "entitycore is not available")
