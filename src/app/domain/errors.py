"""Error codes of the service: the ``code`` of every problem and log line.

A code never changes meaning. HTTP status per code: ``api/problems.py``.
"""

from enum import StrEnum


class ErrorCode(StrEnum):
    """Stable error codes."""

    Unauthenticated = "UNAUTHENTICATED"  # no bearer token, or entitycore refused it
    Forbidden = "FORBIDDEN"  # entitycore said 403
    BadUserInput = "BAD_USER_INPUT"  # a query, path or header value was refused
    NotFound = "NOT_FOUND"  # no such route
    AssetNotFound = "ASSET_NOT_FOUND"  # missing, or not readable by the caller
    AssetNotReady = "ASSET_NOT_READY"  # still uploading (entitycore 409) or being drawn
    AssetTooLarge = "ASSET_TOO_LARGE"  # over ENTITY_CORE_MAX_ASSET_BYTES
    AssetUnreadable = "ASSET_UNREADABLE"  # not the SWC/NWB/JSON the renderer reads
    ContentEmpty = "CONTENT_EMPTY"  # the asset has no bytes
    PlotDataNotFound = "PLOT_DATA_NOT_FOUND"  # no data for the asked target
    ValidationResultNotFound = "VALIDATION_RESULT_NOT_FOUND"  # no model-trace thumbnail
    EntitycoreUnavailable = "ENTITYCORE_UNAVAILABLE"  # timeout, network, 5xx or 429
    # nginx could not run the access check (entitycore or the app down), too many drawings, or one
    # past its deadline
    ServiceUnavailable = "SERVICE_UNAVAILABLE"
    Internal = "INTERNAL"  # a crash; its text never reaches a client


class DomainError(Exception):
    """An expected failure, shown to clients as a problem with a stable code.

    Args:
        code: The stable error code.
        message: A safe, human-readable message (never raw exception text).
        details: Structured, safe context for clients (for example a limit).

    Examples:
        >>> error = DomainError(ErrorCode.AssetTooLarge, "Asset too large", limit=10)
        >>> (error.code, error.details)
        (<ErrorCode.AssetTooLarge: 'ASSET_TOO_LARGE'>, {'limit': 10})
    """

    def __init__(self, code: ErrorCode, message: str, **details: object) -> None:
        """Store the code, message and details."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, object] = details

    def __reduce__(
        self,
    ) -> tuple[type[DomainError], tuple[ErrorCode, str], dict[str, object]]:
        """Pickle by its fields and notes, so it crosses back from a worker process.

        Examples:
            >>> import pickle
            >>> sent = DomainError(ErrorCode.AssetTooLarge, "m", limit=1)
            >>> sent.add_note("why")
            >>> error = pickle.loads(pickle.dumps(sent))
            >>> error.code.value, error.message, error.details, error.__notes__
            ('ASSET_TOO_LARGE', 'm', {'limit': 1}, ['why'])
        """
        return DomainError, (self.code, self.message), self.__dict__
