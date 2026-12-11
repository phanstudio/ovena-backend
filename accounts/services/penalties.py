from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import Iterable

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from accounts.models import (
    Appeal,
    BanCluster,
    Branch,
    Business,
    DriverProfile,
    IdentityBan,
    Penalty,
    Suspension,
    User,
)
from accounts.models.penalties import ROLE_ACCOUNT, normalize_penalty_role
from accounts.services.profiles import (
    PROFILE_BUSINESS_ADMIN,
    PROFILE_BUSINESS_STAFF,
    PROFILE_DRIVER,
)
from accounts.services.suspensions import (
    bump_penalty_version,
    resolve_business_id_for_user,
)

logger = logging.getLogger(__name__)

TEMP_SUSPENSION_STRIKE_THRESHOLD = 3
PERM_SUSPENSION_STRIKE_THRESHOLD = 6
DEFAULT_TEMP_SUSPENSION_DAYS = 7


def hash_identity_value(identifier_type: str, raw_value: str) -> str:
    """
    Normalize plain identifiers (phone, email, device_id) or SHA-256 hash
    sensitive KYC/bank identifiers (bvn_hash, nin_hash, bank_account_hash).
    """
    cleaned = str(raw_value or "").strip()
    if not cleaned:
        return ""

    if identifier_type == IdentityBan.TYPE_EMAIL:
        return cleaned.lower()
    if identifier_type in (IdentityBan.TYPE_PHONE, IdentityBan.TYPE_DEVICE_ID):
        return cleaned.replace(" ", "")

    # Sensitive identifiers: deterministic salted SHA-256
    salt = getattr(settings, "IDENTITY_BAN_SALT", None) or settings.SECRET_KEY
    payload = f"{identifier_type}:{cleaned.lower()}:{salt}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def revoke_user_refresh_tokens(user_id: int) -> int:
    """
    Blacklist all outstanding SimpleJWT refresh tokens for a user.
    """
    try:
        from rest_framework_simplejwt.token_blacklist.models import (
            BlacklistedToken,
            OutstandingToken,
        )

        tokens = OutstandingToken.objects.filter(user_id=user_id)
        count = 0
        for tok in tokens:
            _, created = BlacklistedToken.objects.get_or_create(token=tok)
            if created:
                count += 1
        return count
    except Exception as exc:
        logger.warning("Failed to blacklist refresh tokens for user=%s: %s", user_id, exc)
        return 0


def disconnect_user_websockets(
    *,
    user_id: int | None = None,
    role: str | None = None,
    business_id: int | None = None,
    reason: str = "suspended",
) -> None:
    """
    Push a force-disconnect event to active Django Channels consumers
    subscribed to the user/business control groups.
    """
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return

        groups: list[str] = []
        if user_id:
            if role and role != ROLE_ACCOUNT:
                groups.append(f"user_control_{user_id}_{normalize_penalty_role(role)}")
            else:
                groups.append(f"user_control_{user_id}")
        if business_id:
            groups.append(f"business_control_{business_id}")

        event = {"type": "force.disconnect", "reason": reason}
        for group in groups:
            async_to_sync(channel_layer.group_send)(group, event)
    except Exception as exc:
        logger.debug("WebSocket force-disconnect skipped/failed: %s", exc)


def _send_penalty_notification(user: User | None, title: str, body: str, data: dict | None = None):
    if not user:
        return
    try:
        from notifications.services import notify_user

        notify_user(user=user, title=title, body=body, data=data or {})
    except Exception as exc:
        logger.debug("Penalty notification failed for user=%s: %s", getattr(user, "id", None), exc)


def _evaluate_strike_thresholds(user: User, role: str, business: Business | None = None) -> Suspension | None:
    """
    Atomically evaluate active strike points for (user, role) and issue a
    temporary (>= 3) or permanent (>= 6) suspension if threshold reached.
    """
    now = timezone.now()
    norm_role = normalize_penalty_role(role)

    total_points = int(
        Penalty.objects.filter(
            user=user,
            role=norm_role,
            is_active=True,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .aggregate(total=Sum("points"))["total"]
        or 0
    )

    if total_points >= PERM_SUSPENSION_STRIKE_THRESHOLD:
        target_level = Suspension.LEVEL_PERMANENT
        expires_at = None
        restrictions = [Suspension.RESTRICTION_FULL_LOCK]
    elif total_points >= TEMP_SUSPENSION_STRIKE_THRESHOLD:
        target_level = Suspension.LEVEL_TEMPORARY
        expires_at = now + timedelta(days=DEFAULT_TEMP_SUSPENSION_DAYS)
        restrictions = [
            Suspension.RESTRICTION_NO_ORDERS,
            Suspension.RESTRICTION_NO_DISPATCH,
        ]
    else:
        return None

    # Idempotency: don't duplicate if this threshold was already actioned
    already_actioned = Suspension.objects.filter(
        user=user,
        scope=Suspension.SCOPE_PROFILE,
        role=norm_role,
        level=target_level,
        trigger_type=Suspension.TRIGGER_STRIKE,
    ).exists()
    if already_actioned:
        return None

    return suspend_target(
        scope=Suspension.SCOPE_PROFILE,
        user=user,
        role=norm_role,
        business=business,
        level=target_level,
        restrictions=restrictions,
        reason=f"Automatic {target_level} suspension after reaching {total_points} active penalty points.",
        trigger_type=Suspension.TRIGGER_STRIKE,
        expires_at=expires_at,
    )


@transaction.atomic
def issue_penalty(
    *,
    user: User,
    role: str,
    reason: str,
    points: int = 1,
    category: str = Penalty.CATEGORY_OTHER,
    issued_by: User | None = None,
    issuer_type: str = Penalty.ISSUER_SUPPORT,
    business: Business | None = None,
    source_type: str = "",
    source_id: str = "",
    expires_at=None,
    evidence_asset_ids: Iterable | None = None,
) -> tuple[Penalty, Suspension | None]:
    """
    Create a penalty strike atomically, evaluate strike thresholds,
    bump penalty version, and notify the user.
    Idempotent when (source_type, source_id) is provided.
    """
    norm_role = normalize_penalty_role(role)
    if not norm_role:
        raise ValueError("Penalty role is required.")

    # Lock user row to serialize concurrent strike evaluations
    User.objects.select_for_update().filter(pk=user.pk).first()

    if source_type and source_id:
        existing = Penalty.objects.filter(
            user=user,
            role=norm_role,
            source_type=source_type,
            source_id=str(source_id),
        ).first()
        if existing:
            return existing, None

    penalty = Penalty(
        user=user,
        role=norm_role,
        business=business,
        category=category,
        points=max(1, int(points)),
        reason=reason,
        source_type=source_type,
        source_id=str(source_id) if source_id else "",
        issued_by=issued_by,
        issuer_type=issuer_type or Penalty.ISSUER_SUPPORT,
        expires_at=expires_at,
    )
    penalty._skip_threshold_signal = True
    try:
        penalty.save()
    except IntegrityError:
        existing = Penalty.objects.filter(
            user=user,
            role=norm_role,
            source_type=source_type,
            source_id=str(source_id),
        ).first()
        if existing:
            return existing, None
        raise

    if evidence_asset_ids:
        penalty.evidence_assets.set(list(evidence_asset_ids))

    suspension = _evaluate_strike_thresholds(user, norm_role, business=business)

    # Always bump penalty version so JWT strike count & status stay fresh
    business_id = business.id if business else resolve_business_id_for_user(user, norm_role)
    bump_penalty_version(user_id=user.id, role=norm_role, business_id=business_id)
    transaction.on_commit(
        lambda: _send_penalty_notification(
            user,
            title="Account Penalty Issued",
            body=f"You received a penalty ({penalty.points} pt): {reason}",
            data={"type": "penalty_issued", "penalty_id": penalty.id, "role": norm_role},
        )
    )

    return penalty, suspension


@transaction.atomic
def void_penalty(*, penalty: Penalty, voided_by: User | None = None, reason: str = "") -> Penalty:
    if not penalty.is_active:
        return penalty
    penalty.is_active = False
    penalty.voided_at = timezone.now()
    penalty.voided_by = voided_by
    penalty.void_reason = reason
    penalty.save(update_fields=["is_active", "voided_at", "voided_by", "void_reason"])

    business_id = penalty.business_id or resolve_business_id_for_user(penalty.user, penalty.role)
    bump_penalty_version(
        user_id=penalty.user_id, role=penalty.role, business_id=business_id
    )
    return penalty


@transaction.atomic
def suspend_target(
    *,
    scope: str = Suspension.SCOPE_PROFILE,
    level: str = Suspension.LEVEL_TEMPORARY,
    reason: str = "",
    user: User | None = None,
    role: str | None = None,
    business: Business | None = None,
    issued_by: User | None = None,
    trigger_type: str = Suspension.TRIGGER_MANUAL,
    restrictions: list[str] | None = None,
    duration_days: int | None = None,
    expires_at=None,
    ban_cluster: BanCluster | None = None,
    revoke_tokens: bool = False,
) -> Suspension:
    """
    Unified suspension / ban entry point for profile, account, and business scopes.
    """
    if scope == Suspension.SCOPE_PROFILE:
        if not user or not role:
            raise ValueError("Profile-scoped suspension requires both user and role.")
        norm_role = normalize_penalty_role(role)
    elif scope == Suspension.SCOPE_ACCOUNT:
        if not user:
            raise ValueError("Account-scoped suspension requires user.")
        norm_role = ROLE_ACCOUNT
    elif scope == Suspension.SCOPE_BUSINESS:
        if not business:
            raise ValueError("Business-scoped suspension requires business.")
        norm_role = ""
    else:
        raise ValueError(f"Unsupported suspension scope: {scope}")

    if expires_at is None and duration_days is not None:
        expires_at = timezone.now() + timedelta(days=int(duration_days))
    elif expires_at is None and level == Suspension.LEVEL_TEMPORARY:
        expires_at = timezone.now() + timedelta(days=DEFAULT_TEMP_SUSPENSION_DAYS)

    if restrictions is None:
        if level == Suspension.LEVEL_PERMANENT or scope == Suspension.SCOPE_ACCOUNT:
            restrictions = [Suspension.RESTRICTION_FULL_LOCK]
        elif level == Suspension.LEVEL_TEMPORARY:
            restrictions = [
                Suspension.RESTRICTION_NO_ORDERS,
                Suspension.RESTRICTION_NO_DISPATCH,
            ]
        else:
            restrictions = [Suspension.RESTRICTION_NO_ORDERS]

    suspension = Suspension.objects.create(
        scope=scope,
        user=user,
        role=norm_role,
        business=business,
        ban_cluster=ban_cluster,
        level=level,
        restrictions=list(restrictions),
        reason=reason,
        trigger_type=trigger_type,
        issued_by=issued_by,
        expires_at=expires_at,
    )

    # Operational side effects
    if user and (scope == Suspension.SCOPE_ACCOUNT or norm_role == PROFILE_DRIVER):
        DriverProfile.objects.filter(user=user).update(
            is_online=False, is_available=False
        )

    if scope == Suspension.SCOPE_BUSINESS and business:
        Branch.objects.filter(business=business).update(
            is_accepting_orders=False, is_active=False
        )

    business_id = business.id if business else (
        resolve_business_id_for_user(user, norm_role) if user else None
    )
    user_id = user.id if user else None

    should_revoke = bool(revoke_tokens)

    # Bump DB + cache version immediately so in-transaction and post-commit reads stay consistent
    bump_penalty_version(
        user_id=user_id, role=norm_role or None, business_id=business_id
    )

    def _post_commit():
        disconnect_user_websockets(
            user_id=user_id,
            role=norm_role or None,
            business_id=business_id,
            reason=f"{scope}_{level}_suspended",
        )
        if should_revoke and user_id:
            revoke_user_refresh_tokens(user_id)
        if user:
            _send_penalty_notification(
                user,
                title="Account Restricted",
                body=reason or f"Your account has received a {level} suspension.",
                data={
                    "type": "suspension_issued",
                    "suspension_id": suspension.id,
                    "scope": scope,
                    "level": level,
                },
            )

    transaction.on_commit(_post_commit)
    return suspension


@transaction.atomic
def lift_suspension(
    *,
    suspension: Suspension,
    lifted_by: User | None = None,
    reason: str = "",
    reactivate_branches: bool = True,
) -> Suspension:
    if suspension.lifted_at is not None:
        return suspension

    suspension.lifted_at = timezone.now()
    suspension.lifted_by = lifted_by
    suspension.lift_reason = reason
    suspension.save(update_fields=["lifted_at", "lifted_by", "lift_reason"])

    if (
        reactivate_branches
        and suspension.scope == Suspension.SCOPE_BUSINESS
        and suspension.business_id
    ):
        Branch.objects.filter(business_id=suspension.business_id).update(
            is_active=True, is_accepting_orders=True
        )

    business_id = suspension.business_id or (
        resolve_business_id_for_user(suspension.user, suspension.role)
        if suspension.user_id
        else None
    )

    bump_penalty_version(
        user_id=suspension.user_id,
        role=suspension.role or None,
        business_id=business_id,
    )

    def _post_commit():
        if suspension.user:
            _send_penalty_notification(
                suspension.user,
                title="Suspension Lifted",
                body=reason or "Your account suspension has been lifted.",
                data={
                    "type": "suspension_lifted",
                    "suspension_id": suspension.id,
                },
            )

    transaction.on_commit(_post_commit)
    return suspension


@transaction.atomic
def issue_multi_account_ban(
    *,
    reason: str,
    issued_by: User | None = None,
    user_ids: Iterable[int] | None = None,
    phones: Iterable[str] | None = None,
    emails: Iterable[str] | None = None,
    bvns: Iterable[str] | None = None,
    nins: Iterable[str] | None = None,
    bank_accounts: Iterable[str] | None = None,
    device_ids: Iterable[str] | None = None,
    level: str = Suspension.LEVEL_PERMANENT,
    expires_at=None,
    revoke_tokens: bool = True,
) -> dict:
    """
    Create a BanCluster, denylist all provided identifiers in IdentityBan,
    discover all matching User accounts, and issue linked account-wide
    suspensions for every matched user.
    """
    cluster = BanCluster.objects.create(reason=reason, created_by=issued_by)

    matched_user_ids: set[int] = set(int(uid) for uid in (user_ids or []) if uid)
    phones_list = [str(p).strip() for p in (phones or []) if p]
    emails_list = [str(e).strip().lower() for e in (emails or []) if e]
    bvns_list = [str(v).strip() for v in (bvns or []) if v]
    nins_list = [str(v).strip() for v in (nins or []) if v]
    banks_list = [str(v).strip() for v in (bank_accounts or []) if v]
    devices_list = [str(v).strip() for v in (device_ids or []) if v]

    # Auto-harvest phone/email from explicitly named users so they can't re-register
    if matched_user_ids:
        for u in User.objects.filter(id__in=matched_user_ids):
            if u.phone_number:
                phones_list.append(str(u.phone_number))
            if u.email:
                emails_list.append(u.email.strip().lower())

    # Discover additional accounts sharing phone/email
    if phones_list:
        matched_user_ids.update(
            User.objects.filter(phone_number__in=phones_list).values_list("id", flat=True)
        )
    if emails_list:
        matched_user_ids.update(
            User.objects.filter(email__in=emails_list).values_list("id", flat=True)
        )

    # Create IdentityBan entries (deduplicated)
    identity_specs: list[tuple[str, str]] = []
    for p in set(phones_list):
        identity_specs.append((IdentityBan.TYPE_PHONE, hash_identity_value(IdentityBan.TYPE_PHONE, p)))
    for e in set(emails_list):
        identity_specs.append((IdentityBan.TYPE_EMAIL, hash_identity_value(IdentityBan.TYPE_EMAIL, e)))
    for v in set(bvns_list):
        identity_specs.append((IdentityBan.TYPE_BVN_HASH, hash_identity_value(IdentityBan.TYPE_BVN_HASH, v)))
    for v in set(nins_list):
        identity_specs.append((IdentityBan.TYPE_NIN_HASH, hash_identity_value(IdentityBan.TYPE_NIN_HASH, v)))
    for v in set(banks_list):
        identity_specs.append((IdentityBan.TYPE_BANK_ACCOUNT_HASH, hash_identity_value(IdentityBan.TYPE_BANK_ACCOUNT_HASH, v)))
    for v in set(devices_list):
        identity_specs.append((IdentityBan.TYPE_DEVICE_ID, hash_identity_value(IdentityBan.TYPE_DEVICE_ID, v)))

    created_identity_bans: list[IdentityBan] = []
    for id_type, id_val in identity_specs:
        if not id_val:
            continue
        iban = IdentityBan.objects.create(
            cluster=cluster,
            identifier_type=id_type,
            identifier_value=id_val,
            reason=reason,
            issued_by=issued_by,
            expires_at=expires_at,
        )
        created_identity_bans.append(iban)

    suspensions: list[Suspension] = []
    for user in User.objects.filter(id__in=matched_user_ids):
        susp = suspend_target(
            scope=Suspension.SCOPE_ACCOUNT,
            user=user,
            level=level,
            reason=reason,
            issued_by=issued_by,
            trigger_type=Suspension.TRIGGER_IDENTITY,
            ban_cluster=cluster,
            expires_at=expires_at,
            revoke_tokens=revoke_tokens,
        )
        suspensions.append(susp)

    return {
        "cluster": cluster,
        "suspensions": suspensions,
        "identity_bans": created_identity_bans,
        "affected_user_ids": sorted(matched_user_ids),
    }


@transaction.atomic
def lift_ban_cluster(*, cluster: BanCluster, lifted_by: User | None = None, reason: str = "") -> BanCluster:
    now = timezone.now()
    cluster.is_active = False
    cluster.lifted_at = now
    cluster.lifted_by = lifted_by
    cluster.save(update_fields=["is_active", "lifted_at", "lifted_by"])

    cluster.identity_bans.filter(is_active=True).update(
        is_active=False, lifted_at=now, lifted_by=lifted_by
    )

    for susp in cluster.suspensions.filter(lifted_at__isnull=True):
        lift_suspension(suspension=susp, lifted_by=lifted_by, reason=reason or "Ban cluster lifted")

    return cluster


def check_identity_banned(
    *,
    phone: str | None = None,
    email: str | None = None,
    bvn: str | None = None,
    nin: str | None = None,
    bank_account: str | None = None,
    device_id: str | None = None,
) -> IdentityBan | None:
    """
    Check if any supplied identifier matches an active, non-expired IdentityBan.
    """
    now = timezone.now()
    checks = [
        (IdentityBan.TYPE_PHONE, phone),
        (IdentityBan.TYPE_EMAIL, email),
        (IdentityBan.TYPE_BVN_HASH, bvn),
        (IdentityBan.TYPE_NIN_HASH, nin),
        (IdentityBan.TYPE_BANK_ACCOUNT_HASH, bank_account),
        (IdentityBan.TYPE_DEVICE_ID, device_id),
    ]
    q = Q()
    has_any = False
    for id_type, raw_val in checks:
        if not raw_val:
            continue
        hashed = hash_identity_value(id_type, str(raw_val))
        if hashed:
            q |= Q(identifier_type=id_type, identifier_value=hashed)
            has_any = True

    if not has_any:
        return None

    return (
        IdentityBan.objects.filter(q, is_active=True, lifted_at__isnull=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .first()
    )


@transaction.atomic
def submit_appeal(
    *,
    appellant: User,
    reason: str = "",
    suspension: Suspension | None = None,
    penalty: Penalty | None = None,
    evidence_asset_ids: Iterable | None = None,
) -> Appeal:
    if not suspension and not penalty:
        raise ValueError("An appeal must reference either a suspension or a penalty.")
    if suspension and penalty:
        raise ValueError("An appeal cannot reference both a suspension and a penalty.")

    appeal = Appeal.objects.create(
        appellant=appellant,
        suspension=suspension,
        penalty=penalty,
        reason=reason,
        status=Appeal.STATUS_PENDING,
    )
    if evidence_asset_ids:
        appeal.evidence_assets.set(list(evidence_asset_ids))
    return appeal


@transaction.atomic
def review_appeal(
    *,
    appeal: Appeal,
    reviewer: User,
    decision: str,
    notes: str = "",
    void_penalties: bool = False,
) -> Appeal:
    decision = decision.strip().lower()
    if decision not in (Appeal.STATUS_APPROVED, Appeal.STATUS_REJECTED):
        raise ValueError("Decision must be 'approved' or 'rejected'.")

    appeal.status = decision
    appeal.reviewed_by = reviewer
    appeal.reviewed_at = timezone.now()
    appeal.resolution_notes = notes
    appeal.void_linked_penalties = bool(void_penalties)
    appeal.save(
        update_fields=[
            "status",
            "reviewed_by",
            "reviewed_at",
            "resolution_notes",
            "void_linked_penalties",
            "updated_at",
        ]
    )

    if decision == Appeal.STATUS_APPROVED:
        if appeal.suspension:
            lift_suspension(
                suspension=appeal.suspension,
                lifted_by=reviewer,
                reason=notes or f"Appeal #{appeal.id} approved",
            )
            if void_penalties and appeal.suspension.user_id:
                qs = Penalty.objects.filter(
                    user_id=appeal.suspension.user_id, is_active=True
                )
                if appeal.suspension.role and appeal.suspension.role != ROLE_ACCOUNT:
                    qs = qs.filter(role=appeal.suspension.role)
                for p in qs:
                    void_penalty(
                        penalty=p,
                        voided_by=reviewer,
                        reason=f"Voided via approved appeal #{appeal.id}",
                    )
        elif appeal.penalty:
            void_penalty(
                penalty=appeal.penalty,
                voided_by=reviewer,
                reason=notes or f"Appeal #{appeal.id} approved",
            )
    else:
        if appeal.appellant:
            transaction.on_commit(
                lambda: _send_penalty_notification(
                    appeal.appellant,
                    title="Appeal Rejected",
                    body=notes or "Your appeal was reviewed and rejected.",
                    data={"type": "appeal_rejected", "appeal_id": appeal.id},
                )
            )

    return appeal


def lift_expired_suspensions() -> int:
    """
    Auto-lift all temporary suspensions whose expires_at has elapsed.
    Intended to be called by a periodic Celery task.
    """
    now = timezone.now()
    expired = list(
        Suspension.objects.filter(
            lifted_at__isnull=True,
            expires_at__isnull=False,
            expires_at__lte=now,
        )
    )
    count = 0
    for susp in expired:
        lift_suspension(
            suspension=susp,
            lifted_by=None,
            reason="Suspension duration expired automatically.",
        )
        count += 1
    return count


# ---------------------------------------------------------------------------
# Backward-compatible wrappers
# ---------------------------------------------------------------------------

def record_penalty(*, user, role, reason, issued_by=None, issuer_type=None, **kwargs):
    penalty, _ = issue_penalty(
        user=user,
        role=role,
        reason=reason,
        issued_by=issued_by,
        issuer_type=issuer_type or Penalty.ISSUER_SUPPORT,
        **kwargs,
    )
    return penalty


def record_system_penalty(*, user, role, reason, **kwargs):
    return record_penalty(
        user=user,
        role=role,
        reason=reason,
        issuer_type=Penalty.ISSUER_SYSTEM,
        **kwargs,
    )


def record_sales_penalty(sale, order=None):
    """
    Record an idempotent system penalty for a refunded/cancelled sale
    attributed to the business or driver.
    """
    from payments.models import Sale

    resolved_order = order or getattr(sale, "order", None)
    reason = getattr(sale, "refund_reason", None) or getattr(
        sale, "responsible_party_reason", ""
    ) or f"Order refund fault (sale {sale.id})"
    source_id = str(sale.id)

    if sale.responsible_party == Sale.RESPONSIBLE_BUSINESS:
        target_user = None
        business = None
        if resolved_order and getattr(resolved_order, "branch", None):
            business = getattr(resolved_order.branch, "business", None)
            if business and getattr(business, "admin", None):
                target_user = business.admin.user
            elif getattr(resolved_order.branch, "primary_agent", None):
                target_user = resolved_order.branch.primary_agent.user

        if target_user:
            role = (
                PROFILE_BUSINESS_ADMIN
                if getattr(target_user, "business_admin", None)
                else PROFILE_BUSINESS_STAFF
            )
            return record_system_penalty(
                user=target_user,
                role=role,
                business=business,
                category=Penalty.CATEGORY_REFUND_FAULT,
                reason=reason,
                source_type="sale",
                source_id=source_id,
            )
        logger.warning("record_sales_penalty: could not resolve business user for sale=%s", sale.id)
        return None

    if sale.responsible_party == Sale.RESPONSIBLE_DRIVER:
        driver_user = getattr(sale, "driver", None)
        if driver_user is None and resolved_order and getattr(resolved_order, "driver", None):
            driver_user = resolved_order.driver.user
        elif hasattr(driver_user, "user"):
            driver_user = driver_user.user

        if driver_user:
            return record_system_penalty(
                user=driver_user,
                role=PROFILE_DRIVER,
                category=Penalty.CATEGORY_REFUND_FAULT,
                reason=reason,
                source_type="sale",
                source_id=source_id,
            )
        logger.warning("record_sales_penalty: could not resolve driver user for sale=%s", sale.id)
        return None

    return None
