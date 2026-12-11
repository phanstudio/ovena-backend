from __future__ import annotations

from typing import Set
from accounts.services.profiles import (
    PROFILE_BUSINESS_ADMIN,
    PROFILE_BUSINESS_STAFF,
    PROFILE_CUSTOMER,
    PROFILE_DRIVER,
    PROFILE_APP_ADMIN,
    has_profile,
)


LEGACY_ROLE_ALIASES = {
    "buisnessstaff": "businessstaff",
    "restaurantstaff": "businessstaff",
}


def _normalize_role(role: str | None) -> str | None:
    if not role:
        return None
    if role in LEGACY_ROLE_ALIASES:
        from common.utils.deprecation import emit_deprecation_warning

        emit_deprecation_warning(
            f"role='{role}'",
            f"Use canonical '{LEGACY_ROLE_ALIASES[role]}' instead.",
            remove_after="2027-01-01",
        )
        return LEGACY_ROLE_ALIASES[role]
    return role


def get_user_roles(user) -> Set[str]:
    """
    Derived roles are source-of-truth. Legacy user.role is fallback-only.
    """
    roles: Set[str] = set()

    if not user or not getattr(user, "is_authenticated", False):
        return roles

    if has_profile(user, PROFILE_CUSTOMER):
        roles.add(PROFILE_CUSTOMER)
    if has_profile(user, PROFILE_DRIVER):
        roles.add(PROFILE_DRIVER)
    if has_profile(user, PROFILE_BUSINESS_ADMIN):
        roles.add(PROFILE_BUSINESS_ADMIN)
    if has_profile(user, PROFILE_BUSINESS_STAFF):
        roles.add(PROFILE_BUSINESS_STAFF)
    if has_profile(user, PROFILE_APP_ADMIN):
        roles.add(PROFILE_APP_ADMIN)

    legacy = _normalize_role(getattr(user, "role", None))
    if legacy:
        roles.add(legacy)

    return roles

def has_role_all(user, role: str) -> bool:
    normalized_target = _normalize_role(role)
    return normalized_target in get_user_roles(user)

def has_role(request, role: str) -> bool:
    normalized_target = _normalize_role(role)
    active_profile = None

    if hasattr(request, "auth") and hasattr(request.auth, "get"):
        active_profile = request.auth.get("active_profile")

    if not active_profile:
        active_profile = getattr(request, "active_profile", None)

    if not active_profile and hasattr(request, "user"):
        active_profile = getattr(request.user, "active_profile", None)

    if not active_profile and hasattr(request, "user"):
        # Deprecated fallback when request has no active_profile (e.g. force_authenticate in unit tests)
        from common.utils.deprecation import emit_deprecation_warning

        emit_deprecation_warning(
            "has_role(DB fallback)",
            "Authenticate with a locked active_profile JWT instead of relying on DB fallback.",
            remove_after="2027-01-01",
        )
        return has_profile(request.user, normalized_target)

    return _normalize_role(active_profile) == normalized_target


# def _check_single_role(user, role: str) -> bool:
#     if role in (PROFILE_CUSTOMER, PROFILE_DRIVER, PROFILE_BUSINESS_ADMIN, PROFILE_BUSINESS_STAFF):
#         return has_profile(user, role)  # uses profile cache
#     # fallback to legacy user.role field
#     return _normalize_role(getattr(user, "role", None)) == role
