from __future__ import annotations

import logging
from typing import Any

from django.core.cache import cache
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework_simplejwt.settings import api_settings

from accounts.models.penalties import (
    ROLE_ACCOUNT,
    normalize_penalty_role,
)
from accounts.services.profiles import (
    PROFILE_APP_ADMIN,
    PROFILE_BUSINESS_ADMIN,
    PROFILE_BUSINESS_STAFF,
    PROFILE_CUSTOMER,
    PROFILE_DRIVER,
)
from common.utils.deprecation import deprecated

logger = logging.getLogger(__name__)

SUSPENSION_TTL = int(api_settings.ACCESS_TOKEN_LIFETIME.total_seconds())
EPOCH_TTL = 24 * 60 * 60  # 24 hours; DB is durable fallback on cache miss

_LEVEL_RANK = {
    "restricted": 1,
    "temporary": 2,
    "permanent": 3,
}

_SCOPE_RANK = {
    "profile": 1,
    "business": 2,
    "account": 3,
}


def _state_key(user_id: int, role: str | None = None, business_id: int | None = None) -> str:
    r = normalize_penalty_role(role) or ROLE_ACCOUNT
    b = business_id or 0
    return f"auth:penalty_state:{user_id}:{r}:{b}"


def _user_epoch_key(user_id: int) -> str:
    return f"auth:pv:u:{user_id}"


def _business_epoch_key(business_id: int) -> str:
    return f"auth:pv:b:{business_id}"


def _legacy_key(user_id: int, role: str | None = None) -> str:
    r = normalize_penalty_role(role) or ROLE_ACCOUNT
    return f"user:suspended:{user_id}:{r}"


def resolve_business_id_for_user(user, role: str | None = None) -> int | None:
    """
    Resolve the associated Business ID for business-scoped roles without
    triggering unnecessary queries if already prefetched/selected.
    """
    if not user:
        return None
    norm_role = normalize_penalty_role(role)
    if norm_role == PROFILE_BUSINESS_ADMIN:
        ba = getattr(user, "business_admin", None)
        return getattr(ba, "business_id", None) if ba else None
    if norm_role == PROFILE_BUSINESS_STAFF:
        pa = getattr(user, "primary_agent", None)
        branch = getattr(pa, "branch", None) if pa else None
        return getattr(branch, "business_id", None) if branch else None
    return None


def get_current_epoch(user_id: int | None, business_id: int | None = None) -> int:
    """
    Fast Redis epoch lookup (single MGET) with DB fallback on cache miss.
    Sum of user epoch + business epoch guarantees any bump to either target
    strictly increases the combined version.
    """
    keys = []
    u_key = _user_epoch_key(user_id) if user_id else None
    b_key = _business_epoch_key(business_id) if business_id else None
    if u_key:
        keys.append(u_key)
    if b_key:
        keys.append(b_key)
    if not keys:
        return 1

    cached = cache.get_many(keys)
    total = 0

    if u_key:
        u_val = cached.get(u_key)
        if u_val is None:
            from accounts.models import User

            u_val = (
                User.objects.filter(pk=user_id)
                .values_list("penalty_version", flat=True)
                .first()
                or 1
            )
            cache.set(u_key, int(u_val), EPOCH_TTL)
        total += int(u_val)

    if b_key:
        b_val = cached.get(b_key)
        if b_val is None:
            from accounts.models import Business

            b_val = (
                Business.objects.filter(pk=business_id)
                .values_list("penalty_version", flat=True)
                .first()
                or 1
            )
            cache.set(b_key, int(b_val), EPOCH_TTL)
        total += int(b_val)

    return total


def bump_penalty_version(
    *,
    user_id: int | None = None,
    role: str | None = None,
    business_id: int | None = None,
) -> int:
    """
    Atomically increment durable penalty_version in DB, update Redis epoch,
    and evict cached penalty snapshots so changes take effect immediately.
    """
    new_total = 0

    if user_id:
        from accounts.models import User

        User.objects.filter(pk=user_id).update(penalty_version=F("penalty_version") + 1)
        u_val = (
            User.objects.filter(pk=user_id)
            .values_list("penalty_version", flat=True)
            .first()
            or 1
        )
        cache.set(_user_epoch_key(user_id), int(u_val), EPOCH_TTL)
        clear_suspension_cache(user_id, role=role, business_id=business_id)
        new_total += int(u_val)

    if business_id:
        from accounts.models import Business, BusinessAdmin, PrimaryAgent

        Business.objects.filter(pk=business_id).update(
            penalty_version=F("penalty_version") + 1
        )
        b_val = (
            Business.objects.filter(pk=business_id)
            .values_list("penalty_version", flat=True)
            .first()
            or 1
        )
        cache.set(_business_epoch_key(business_id), int(b_val), EPOCH_TTL)
        new_total += int(b_val)

        # Evict cached snapshots for the business admin and all branch staff
        admin_uid = (
            BusinessAdmin.objects.filter(business_id=business_id)
            .values_list("user_id", flat=True)
            .first()
        )
        if admin_uid:
            clear_suspension_cache(admin_uid, role=PROFILE_BUSINESS_ADMIN, business_id=business_id)

        staff_uids = list(
            PrimaryAgent.objects.filter(branch__business_id=business_id).values_list(
                "user_id", flat=True
            )
        )
        for suid in staff_uids:
            clear_suspension_cache(suid, role=PROFILE_BUSINESS_STAFF, business_id=business_id)

    return new_total or 1


def _compute_penalty_state_from_db(
    user_id: int,
    role: str | None = None,
    business_id: int | None = None,
) -> dict[str, Any]:
    from accounts.models import Penalty, Suspension

    now = timezone.now()
    norm_role = normalize_penalty_role(role)

    # Active, non-expired suspensions matching account, profile, or business scope
    scope_filter = Q(user_id=user_id, scope=Suspension.SCOPE_ACCOUNT)
    if norm_role and norm_role != ROLE_ACCOUNT:
        scope_filter |= Q(user_id=user_id, scope=Suspension.SCOPE_PROFILE, role=norm_role)
    else:
        scope_filter |= Q(user_id=user_id, scope=Suspension.SCOPE_PROFILE)

    if business_id:
        scope_filter |= Q(business_id=business_id, scope=Suspension.SCOPE_BUSINESS)

    active_suspensions = list(
        Suspension.objects.filter(
            scope_filter,
            lifted_at__isnull=True,
            starts_at__lte=now,
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
    )

    # Count active, non-expired strike points for this user (+ role if provided)
    pen_qs = Penalty.objects.filter(
        user_id=user_id,
        is_active=True,
    ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
    if norm_role and norm_role != ROLE_ACCOUNT:
        pen_qs = pen_qs.filter(Q(role=norm_role) | Q(role=ROLE_ACCOUNT))
    strikes = int(pen_qs.aggregate(total=Sum("points"))["total"] or 0)

    # Sync epoch directly from DB so Redis is always authoritative after any DB state change
    from accounts.models import Business, User

    u_val = (
        User.objects.filter(pk=user_id).values_list("penalty_version", flat=True).first()
        or 1
    )
    cache.set(_user_epoch_key(user_id), int(u_val), EPOCH_TTL)
    epoch = int(u_val)
    if business_id:
        b_val = (
            Business.objects.filter(pk=business_id)
            .values_list("penalty_version", flat=True)
            .first()
            or 1
        )
        cache.set(_business_epoch_key(business_id), int(b_val), EPOCH_TTL)
        epoch += int(b_val)

    if not active_suspensions:
        return {
            "v": epoch,
            "status": "clear",
            "suspended": False,
            "level": None,
            "scope": None,
            "suspension_id": None,
            "expires_at": None,
            "strikes": strikes,
            "restrictions": [],
            "can_appeal": False,
            "reason": "",
        }

    # Choose primary (most severe) suspension
    primary = max(
        active_suspensions,
        key=lambda s: (
            _LEVEL_RANK.get(s.level, 0),
            _SCOPE_RANK.get(s.scope, 0),
            s.created_at,
        ),
    )

    # Union all restrictions across active suspensions
    restrictions_set: set[str] = set()
    for s in active_suspensions:
        if s.restrictions:
            restrictions_set.update(str(r) for r in s.restrictions)
        elif s.level in (Suspension.LEVEL_TEMPORARY, Suspension.LEVEL_PERMANENT):
            restrictions_set.add(Suspension.RESTRICTION_FULL_LOCK)

    is_full_suspension = primary.level in (
        Suspension.LEVEL_TEMPORARY,
        Suspension.LEVEL_PERMANENT,
    )
    status_label = "suspended" if is_full_suspension else "restricted"

    return {
        "v": epoch,
        "status": status_label,
        "suspended": is_full_suspension,
        "level": primary.level,
        "scope": primary.scope,
        "suspension_id": primary.id,
        "expires_at": primary.expires_at.isoformat() if primary.expires_at else None,
        "strikes": strikes,
        "restrictions": sorted(restrictions_set),
        "can_appeal": True,
        "reason": primary.reason or "",
    }


def get_penalty_state(
    user_id: int | None,
    role: str | None = None,
    business_id: int | None = None,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    if not user_id:
        return {
            "v": 1,
            "status": "clear",
            "suspended": False,
            "level": None,
            "scope": None,
            "suspension_id": None,
            "expires_at": None,
            "strikes": 0,
            "restrictions": [],
            "can_appeal": False,
            "reason": "",
        }

    key = _state_key(user_id, role, business_id)
    if not force_refresh:
        cached = cache.get(key)
        if isinstance(cached, dict):
            # Guard against a cached temporary suspension whose expires_at just elapsed
            exp_str = cached.get("expires_at")
            if exp_str:
                exp_dt = parse_datetime(exp_str)
                if exp_dt and exp_dt <= timezone.now():
                    cached = None
            if cached is not None:
                return cached

    state = _compute_penalty_state_from_db(user_id, role=role, business_id=business_id)
    cache.set(key, state, SUSPENSION_TTL)
    return state


def build_jwt_penalty_claim(
    user,
    role: str | None = None,
    business_id: int | None = None,
) -> dict[str, Any]:
    """
    Build the compact penalty claim embedded in JWT access & refresh tokens.
    Omits free-text reason to keep token size small.
    """
    if not user or not getattr(user, "id", None):
        return {
            "v": 1,
            "status": "clear",
            "level": None,
            "scope": None,
            "expires_at": None,
            "strikes": 0,
            "restrictions": [],
            "can_appeal": False,
        }

    resolved_bid = business_id if business_id is not None else resolve_business_id_for_user(user, role)
    state = get_penalty_state(user.id, role=role, business_id=resolved_bid, force_refresh=True)
    return {
        "v": state["v"],
        "status": state["status"],
        "level": state["level"],
        "scope": state["scope"],
        "expires_at": state["expires_at"],
        "strikes": state["strikes"],
        "restrictions": state["restrictions"],
        "can_appeal": state["can_appeal"],
    }


def verify_jwt_penalty_state(
    token_payload: Any,
    user_id: int,
    role: str | None = None,
    business_id: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    Verify a request's JWT penalty claim against the live Redis epoch.
    Returns (effective_state, needs_token_refresh).

    - Hot path: 1 Redis MGET, 0 DB queries when JWT epoch matches live epoch
      and any temporary suspension has not expired.
    - Stale path (mid-session ban, appeal approval, or expiry): fetches fresh
      state from cache/DB and signals needs_token_refresh=True.
    """
    token_penalty = None
    if token_payload is not None and hasattr(token_payload, "get"):
        raw = token_payload.get("penalty")
        if isinstance(raw, dict):
            token_penalty = raw

    live_epoch = get_current_epoch(user_id, business_id)

    if token_penalty is not None:
        token_v = int(token_penalty.get("v") or 0)
        exp_str = token_penalty.get("expires_at")
        expired_in_token = False
        if exp_str:
            exp_dt = parse_datetime(exp_str)
            if exp_dt and exp_dt <= timezone.now():
                expired_in_token = True

        if token_v == live_epoch and not expired_in_token:
            state = dict(token_penalty)
            state["suspended"] = state.get("status") == "suspended"
            return state, False

    # Stale token or legacy token without structured penalty claim -> live state
    fresh = get_penalty_state(user_id, role=role, business_id=business_id)
    needs_refresh = token_penalty is not None
    return fresh, needs_refresh


def is_suspended(
    user_id: int | None,
    role: str | None = None,
    business_id: int | None = None,
) -> bool:
    """
    Check if a user has an active (unlifted, non-expired) suspension for a given
    role, account-wide, or business-wide.
    """
    if not user_id:
        return False
    state = get_penalty_state(user_id, role=role, business_id=business_id)
    return bool(state.get("suspended"))


def is_restricted(
    user_id: int | None,
    role: str | None = None,
    restriction: str = "full_lock",
    business_id: int | None = None,
) -> bool:
    """
    Check if a user/role/business is blocked from a specific capability
    (e.g. 'no_withdrawals', 'no_orders', 'no_dispatch', 'full_lock').
    """
    if not user_id:
        return False
    state = get_penalty_state(user_id, role=role, business_id=business_id)
    restrictions = state.get("restrictions") or []
    return "full_lock" in restrictions or restriction in restrictions


@deprecated(
    "Use accounts.services.penalties.suspend_target / lift_suspension instead.",
    remove_after="2027-01-01",
)
def set_suspended(user_id: int, role: str | None = None, value: bool = True):
    """Deprecated backward-compatible helper for legacy callers."""
    cache.set(_legacy_key(user_id, role), value, SUSPENSION_TTL)
    clear_suspension_cache(user_id, role=role)


def clear_suspension_cache(
    user_id: int | None,
    role: str | None = None,
    business_id: int | None = None,
):
    """
    Clear all cached penalty/suspension snapshots for a user (and optional business).
    """
    if not user_id:
        return

    roles_to_clear = {
        ROLE_ACCOUNT,
        PROFILE_DRIVER,
        PROFILE_BUSINESS_ADMIN,
        PROFILE_BUSINESS_STAFF,
        PROFILE_CUSTOMER,
        PROFILE_APP_ADMIN,
    }
    if role:
        roles_to_clear.add(normalize_penalty_role(role))

    bids = {0}
    if business_id:
        bids.add(business_id)

    keys_to_delete = [f"driver:suspended:{user_id}"]
    for r in roles_to_clear:
        keys_to_delete.append(_legacy_key(user_id, r))
        for b in bids:
            keys_to_delete.append(_state_key(user_id, r, b))

    cache.delete_many(keys_to_delete)
