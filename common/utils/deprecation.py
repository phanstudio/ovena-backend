from __future__ import annotations

import functools
import logging
import warnings
from typing import Callable

logger = logging.getLogger("ovena.deprecation")


def emit_deprecation_warning(
    symbol: str,
    reason: str = "",
    *,
    remove_after: str = "",
    stacklevel: int = 3,
) -> None:
    parts = [f"'{symbol}' is deprecated"]
    if remove_after:
        parts.append(f"(scheduled for removal after {remove_after})")
    if reason:
        parts.append(f": {reason}")
    message = " ".join(parts)
    warnings.warn(message, DeprecationWarning, stacklevel=stacklevel)
    logger.warning("DEPRECATION: %s", message)


def deprecated(reason: str = "", *, remove_after: str = "") -> Callable:
    """
    Decorator for marking functions, methods, or view classes as deprecated.
    Emits a standard Python DeprecationWarning and logs a structured warning
    whenever the decorated function is called or the view handles a request.
    """

    def decorator(obj):
        symbol = getattr(obj, "__qualname__", getattr(obj, "__name__", str(obj)))

        if isinstance(obj, type):
            orig_dispatch = getattr(obj, "dispatch", None)
            if callable(orig_dispatch):

                @functools.wraps(orig_dispatch)
                def wrapped_dispatch(self, request, *args, **kwargs):
                    emit_deprecation_warning(
                        symbol, reason, remove_after=remove_after, stacklevel=3
                    )
                    response = orig_dispatch(self, request, *args, **kwargs)
                    if response is not None and hasattr(response, "__setitem__"):
                        response["X-Deprecated"] = "true"
                        if remove_after:
                            response["X-Deprecated-Sunset"] = remove_after
                    return response

                obj.dispatch = wrapped_dispatch
            else:
                orig_init = obj.__init__

                @functools.wraps(orig_init)
                def wrapped_init(self, *args, **kwargs):
                    emit_deprecation_warning(
                        symbol, reason, remove_after=remove_after, stacklevel=3
                    )
                    return orig_init(self, *args, **kwargs)

                obj.__init__ = wrapped_init

            obj.__deprecated__ = True
            obj.__deprecation_reason__ = reason
            return obj

        @functools.wraps(obj)
        def wrapper(*args, **kwargs):
            emit_deprecation_warning(
                symbol, reason, remove_after=remove_after, stacklevel=3
            )
            return obj(*args, **kwargs)

        wrapper.__deprecated__ = True
        wrapper.__deprecation_reason__ = reason
        return wrapper

    return decorator
