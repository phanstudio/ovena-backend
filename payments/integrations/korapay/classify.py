from payments.integrations.errors import PaymentError, PermanentPaymentError, TemporaryPaymentError
from payments.integrations.korapay.errors import KorapayAPIError, KorapayRequestError

_TRANSIENT_MESSAGE_MARKERS = (
    "timeout",
    "timed out",
    "temporarily unavailable",
    "service unavailable",
    "try again",
    "internal server error",
    "gateway",
    "rate limit",
    "too many requests",
)


def classify_korapay_error(exc: Exception) -> PaymentError:
    """Map Korapay client exceptions onto Temporary/Permanent payment errors."""
    if isinstance(exc, KorapayRequestError):
        return TemporaryPaymentError(str(exc))

    if isinstance(exc, KorapayAPIError):
        if exc.status_code and (exc.status_code >= 500 or exc.status_code == 429):
            return TemporaryPaymentError(str(exc))
        message = (exc.args[0] if exc.args else "").lower()
        if any(marker in message for marker in _TRANSIENT_MESSAGE_MARKERS):
            return TemporaryPaymentError(str(exc))
        return PermanentPaymentError(str(exc))

    return PermanentPaymentError(str(exc))
