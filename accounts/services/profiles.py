from __future__ import annotations

from typing import Optional

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import QuerySet


PROFILE_CUSTOMER = "customer"
PROFILE_DRIVER = "driver"
PROFILE_BUSINESS_ADMIN = "businessadmin"
PROFILE_BUSINESS_STAFF = "businessstaff"
PROFILE_APP_ADMIN = "appadmin"

_LEGACY_ALIASES = {
    "buisnessstaff": PROFILE_BUSINESS_STAFF,
    "restaurantstaff": PROFILE_BUSINESS_STAFF,
}

PROFILE_PREFETCHES = {
    PROFILE_CUSTOMER: {
        "select": ["customer_profile"],
    },
    PROFILE_DRIVER: {
        "select": ["driver_profile"],
    },
    PROFILE_BUSINESS_ADMIN: {
        "select": ["business_admin"],
    },
    PROFILE_BUSINESS_STAFF: {
        "select": ["primary_agent", "primary_agent__branch"],
    },
    PROFILE_APP_ADMIN: {
        "select": ["app_admin"],
    },
}


def normalize_profile_type(profile_type: Optional[str]) -> Optional[str]:
    if not profile_type:
        return None
    pt = profile_type.strip().lower()
    if pt in _LEGACY_ALIASES:
        from common.utils.deprecation import emit_deprecation_warning

        emit_deprecation_warning(
            f"profile_type='{pt}'",
            f"Use canonical '{_LEGACY_ALIASES[pt]}' instead.",
            remove_after="2027-01-01",
        )
        return _LEGACY_ALIASES[pt]
    return pt


def has_profile(user, profile_type: str) -> bool:
    return get_profile(user, profile_type) is not None


def validate_active_profile(user, profile_type: str | None) -> bool:
    if not profile_type:
        return False
    pt = normalize_profile_type(profile_type)
    return has_profile(user, pt)


def get_default_profile_for_user(user) -> Optional[str]:
    """
    Returns the first available profile type for the user in standard precedence:
    Customer, Driver, Business Admin, Business Staff, App Admin.
    """
    for pt in [
        PROFILE_CUSTOMER,
        PROFILE_DRIVER,
        PROFILE_BUSINESS_ADMIN,
        PROFILE_BUSINESS_STAFF,
        PROFILE_APP_ADMIN,
    ]:
        if has_profile(user, pt):
            return pt
    return None


def resolve_active_profile_type(
    *, request=None, user, allowed_types: list[str] | None = None
) -> Optional[str]:
    """
    Resolve profile context for a user/request:
    1. token claim 'active_profile' (if present in request._auth or request.auth)
    2. first allowed profile type user actually has from DB / cache
    """
    if allowed_types:
        normalized_allowed = [normalize_profile_type(t) for t in allowed_types]
        normalized_allowed = [t for t in normalized_allowed if t]
    else:
        normalized_allowed = [
            PROFILE_CUSTOMER,
            PROFILE_DRIVER,
            PROFILE_BUSINESS_ADMIN,
            PROFILE_BUSINESS_STAFF,
            PROFILE_APP_ADMIN,
        ]

    auth = None
    if request is not None:
        auth = getattr(request, "_auth", None) or getattr(request, "auth", None)

    token_type = None
    if auth is not None and hasattr(auth, "get"):
        try:
            token_type = normalize_profile_type(auth.get("active_profile"))
        except Exception:
            token_type = None

    if (
        token_type
        and token_type in normalized_allowed
        and has_profile(user, token_type)
    ):
        return token_type

    for profile_type in normalized_allowed:
        if has_profile(user, profile_type):
            return profile_type

    return None


def apply_profile_fetches(
    queryset: QuerySet, profile_types: list[str] | None = None
) -> QuerySet:
    """
    Apply the correct select_related/prefetch_related for given profile types.
    Pass None to load all profiles.

    Usage:
        qs = apply_profile_fetches(User.objects.filter(...), [PROFILE_CUSTOMER, PROFILE_DRIVER])
        qs = apply_profile_fetches(User.objects.filter(...))  # loads everything
    """
    types = profile_types or list(PROFILE_PREFETCHES.keys())

    selects = []
    prefetches = []

    for pt in types:
        normalized = normalize_profile_type(pt)
        config = PROFILE_PREFETCHES.get(normalized)
        if not config:
            continue
        selects.extend(config.get("select", []))
        prefetches.extend(config.get("prefetch", []))

    if selects:
        queryset = queryset.select_related(*selects)
    if prefetches:
        queryset = queryset.prefetch_related(*prefetches)

    return queryset


def _profile_cache(user) -> dict:
    """Lazy per-request cache stored on the user object."""
    if not hasattr(user, "_profile_cache"):
        user._profile_cache = {}
    return user._profile_cache


def get_profile(user, profile_type: str):

    pt = normalize_profile_type(profile_type)
    if not user or not getattr(user, "is_authenticated", False) or not pt:
        return None

    cache = _profile_cache(user)

    _SENTINEL = object()  # defined at module level ideally
    cached = cache.get(pt, _SENTINEL)
    if cached is not _SENTINEL:
        return cached  # returns None if explicitly cached as missing

    result = retieve_profile(user, profile_type)

    cache[pt] = result  # cache None too — explicit miss
    return result


def retieve_profile(user, profile_type: str):
    pt = normalize_profile_type(profile_type)
    result = None

    if pt == PROFILE_CUSTOMER:
        try:
            result = user.customer_profile
        except ObjectDoesNotExist:
            result = None

    elif pt == PROFILE_DRIVER:
        try:
            result = user.driver_profile
        except ObjectDoesNotExist:
            result = None

    elif pt == PROFILE_BUSINESS_ADMIN:
        try:
            result = user.business_admin
        except ObjectDoesNotExist:
            result = None

    elif pt == PROFILE_BUSINESS_STAFF:
        try:
            result = user.primary_agent
        except ObjectDoesNotExist:
            result = None

    elif pt == PROFILE_APP_ADMIN:
        try:
            result = user.app_admin
        except ObjectDoesNotExist:
            result = None

    return result
