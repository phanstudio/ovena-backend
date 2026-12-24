class KorapayClientError(Exception):
    """Base exception for Korapay integration errors."""


class KorapayRequestError(KorapayClientError):
    """Raised on network/transport/timeout/5xx errors talking to Korapay."""


class KorapayAPIError(KorapayClientError):
    """Raised when Korapay returns a non-success response or 4xx error."""

    def __init__(self, message: str, status_code: int | None = None, payload: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}
