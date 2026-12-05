from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from coupons_discount.models import Coupons, UserCouponWallet
from menu.models import Order, OrderStatus
from referrals.constants import FRAUD_STATUS_CLEAN
from referrals.models import ProfileReferral, ReferralPayout

from .analytics import _apply_window, _round_decimal
from .periods import PeriodWindow

User = get_user_model()


def compute_coupon_status(coupon: Coupons, now=None) -> str:
    """Compute effective operational status of a coupon."""
    now = now or timezone.now()
    if not coupon.is_active:
        return "inactive"
    if coupon.valid_from and coupon.valid_from > now:
        return "scheduled"
    if coupon.valid_until and coupon.valid_until < now:
        return "expired"
    if coupon.max_uses is not None and coupon.uses_count >= coupon.max_uses:
        return "exhausted"
    return "active"


def _resolve_user_display_name(user) -> str:
    if hasattr(user, "customer_profile") and user.customer_profile and user.customer_profile.name:
        return user.customer_profile.name
    if hasattr(user, "driver_profile") and user.driver_profile and user.driver_profile.full_name:
        return user.driver_profile.full_name
    if hasattr(user, "app_admin") and user.app_admin and user.app_admin.name:
        return user.app_admin.name
    return user.email or str(user.phone_number or "")


def get_referral_leaderboard(
    window: PeriodWindow,
    role: str | None = None,
) -> list[dict]:
    """Aggregate referral leaderboard ranked by clean conversions and total referrals."""
    qs = _apply_window(ProfileReferral.objects.all(), window, "created_at")
    if role:
        qs = qs.filter(referrer_role=role)

    stats = list(
        qs.values("referrer_user_id")
        .annotate(
            total_referrals=Count("id"),
            converted_referrals=Count(
                "id",
                filter=Q(converted_at__isnull=False, fraud_status=FRAUD_STATUS_CLEAN),
            ),
            unpaid_conversions=Count(
                "id",
                filter=Q(
                    converted_at__isnull=False,
                    is_consumed=False,
                    fraud_status=FRAUD_STATUS_CLEAN,
                ),
            ),
            flagged_referrals=Count("id", filter=~Q(fraud_status=FRAUD_STATUS_CLEAN)),
        )
    )
    if not stats:
        return []

    user_ids = [row["referrer_user_id"] for row in stats]
    users = (
        User.objects.filter(id__in=user_ids)
        .select_related("customer_profile", "driver_profile", "app_admin")
    )
    user_by_id = {u.id: u for u in users}

    # Dominant referrer role per user in the filtered set
    role_rows = qs.values("referrer_user_id", "referrer_role").annotate(c=Count("id")).order_by("-c")
    role_by_user: dict[int, str] = {}
    for rr in role_rows:
        role_by_user.setdefault(rr["referrer_user_id"], rr["referrer_role"])

    payouts_qs = _apply_window(
        ReferralPayout.objects.filter(user_id__in=user_ids),
        window,
        "created_at",
    )
    payouts_by_user = {
        row["user_id"]: row["total_amount"] or Decimal("0")
        for row in payouts_qs.values("user_id").annotate(total_amount=Sum("amount"))
    }

    rows = []
    for stat in stats:
        uid = stat["referrer_user_id"]
        user = user_by_id.get(uid)
        if not user:
            continue
        total = stat["total_referrals"]
        converted = stat["converted_referrals"]
        conv_rate = round((converted / total) * 100, 2) if total > 0 else 0.0
        rows.append({
            "user_id": uid,
            "name": _resolve_user_display_name(user),
            "email": user.email,
            "phone_number": str(user.phone_number) if user.phone_number else None,
            "referrer_role": role_by_user.get(uid, ""),
            "total_referrals": total,
            "converted_referrals": converted,
            "unpaid_conversions": stat["unpaid_conversions"],
            "flagged_referrals": stat["flagged_referrals"],
            "conversion_rate_percent": conv_rate,
            "total_payouts_ngn": _round_decimal(payouts_by_user.get(uid, Decimal("0"))),
        })

    rows.sort(
        key=lambda r: (r["converted_referrals"], r["total_referrals"], r["total_payouts_ngn"]),
        reverse=True,
    )
    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
    return rows


def _filter_coupons_queryset(
    *,
    scope: str | None = None,
    is_reward: str | bool | None = None,
    business_id: int | None = None,
):
    qs = Coupons.objects.select_related("business").order_by("-created_at")
    if scope:
        qs = qs.filter(scope=scope)
    if business_id:
        qs = qs.filter(business_id=business_id)
    if is_reward is not None:
        if isinstance(is_reward, str):
            norm = is_reward.strip().lower()
            if norm in {"true", "1", "yes"}:
                qs = qs.filter(is_reward=True)
            elif norm in {"false", "0", "no"}:
                qs = qs.filter(is_reward=False)
        else:
            qs = qs.filter(is_reward=bool(is_reward))
    return qs


def get_campaign_performance(
    window: PeriodWindow,
    status_filter: str | None = None,
    scope: str | None = None,
    is_reward: str | bool | None = None,
    business_id: int | None = None,
) -> tuple[dict, list[dict]]:
    """
    Company/campaign performance across coupons:
    reach, conversions, conversion_rate_percent, revenue_ngn, discount_given_ngn, and status.
    """
    now = timezone.now()
    coupons = list(
        _filter_coupons_queryset(scope=scope, is_reward=is_reward, business_id=business_id)
    )
    coupon_ids = [c.id for c in coupons]

    order_stats_map: dict[int, dict] = {}
    wallet_stats_map: dict[int, dict] = {}

    if coupon_ids:
        orders_qs = _apply_window(
            Order.objects.filter(coupons_id__in=coupon_ids),
            window,
            "created_at",
        )
        for row in orders_qs.values("coupons_id").annotate(
            total_orders=Count("id"),
            delivered_orders=Count("id", filter=Q(status=OrderStatus.DELIVERED)),
            revenue_ngn=Coalesce(
                Sum("grand_total", filter=Q(status=OrderStatus.DELIVERED)),
                Decimal("0"),
            ),
            discount_given_ngn=Coalesce(
                Sum("discount_total", filter=Q(status=OrderStatus.DELIVERED)),
                Decimal("0"),
            ),
        ):
            order_stats_map[row["coupons_id"]] = row

        wallets_qs = _apply_window(
            UserCouponWallet.objects.filter(coupon_id__in=coupon_ids),
            window,
            "awarded_at",
        )
        for row in wallets_qs.values("coupon_id").annotate(
            awarded_count=Count("id"),
            redeemed_count=Count("id", filter=Q(is_used=True)),
        ):
            wallet_stats_map[row["coupon_id"]] = row

    normalized_status = (status_filter or "").strip().lower()
    rows = []
    total_reach = 0
    total_conversions = 0
    total_revenue = Decimal("0")
    total_discount = Decimal("0")
    active_campaigns = 0

    for coupon in coupons:
        c_status = compute_coupon_status(coupon, now=now)
        if normalized_status and c_status != normalized_status:
            continue

        o_stat = order_stats_map.get(coupon.id, {})
        w_stat = wallet_stats_map.get(coupon.id, {})

        if coupon.is_reward:
            reach = w_stat.get("awarded_count", 0)
            conversions = max(
                o_stat.get("delivered_orders", 0),
                w_stat.get("redeemed_count", 0),
            )
        else:
            reach = o_stat.get("total_orders", 0)
            conversions = o_stat.get("delivered_orders", 0)

        conversion_rate = round((conversions / reach) * 100, 2) if reach > 0 else 0.0
        revenue_ngn = _round_decimal(o_stat.get("revenue_ngn", Decimal("0")))
        discount_ngn = _round_decimal(o_stat.get("discount_given_ngn", Decimal("0")))

        if c_status == "active":
            active_campaigns += 1
        total_reach += reach
        total_conversions += conversions
        total_revenue += revenue_ngn
        total_discount += discount_ngn

        rows.append({
            "coupon_id": coupon.id,
            "code": coupon.code,
            "description": coupon.description,
            "coupon_type": coupon.coupon_type,
            "scope": coupon.scope,
            "business_id": coupon.business_id,
            "business_name": coupon.business.business_name if coupon.business else None,
            "is_reward": coupon.is_reward,
            "status": c_status,
            "reach": reach,
            "conversions": conversions,
            "conversion_rate_percent": conversion_rate,
            "revenue_ngn": revenue_ngn,
            "discount_given_ngn": discount_ngn,
            "valid_from": coupon.valid_from.isoformat() if coupon.valid_from else None,
            "valid_until": coupon.valid_until.isoformat() if coupon.valid_until else None,
        })

    rows.sort(key=lambda r: (r["revenue_ngn"], r["conversions"], r["reach"]), reverse=True)

    overall_rate = round((total_conversions / total_reach) * 100, 2) if total_reach > 0 else 0.0
    summary = {
        "total_campaigns": len(rows),
        "active_campaigns": active_campaigns,
        "total_reach": total_reach,
        "total_conversions": total_conversions,
        "overall_conversion_rate_percent": overall_rate,
        "total_revenue_ngn": _round_decimal(total_revenue),
        "total_discount_given_ngn": _round_decimal(total_discount),
    }
    return summary, rows


def get_coupon_usage(
    status_filter: str | None = None,
    scope: str | None = None,
    is_reward: str | bool | None = None,
    business_id: int | None = None,
) -> list[dict]:
    """Return coupon usage vs max_uses, remaining uses, and utilization percentage."""
    now = timezone.now()
    coupons = _filter_coupons_queryset(scope=scope, is_reward=is_reward, business_id=business_id)
    normalized_status = (status_filter or "").strip().lower()

    rows = []
    for coupon in coupons:
        c_status = compute_coupon_status(coupon, now=now)
        if normalized_status and c_status != normalized_status:
            continue

        max_uses = coupon.max_uses
        uses_count = coupon.uses_count
        if max_uses is not None:
            remaining_uses = max(max_uses - uses_count, 0)
            usage_rate = round(min((uses_count / max_uses) * 100, 100.0), 2) if max_uses > 0 else 0.0
        else:
            remaining_uses = None
            usage_rate = None

        rows.append({
            "coupon_id": coupon.id,
            "code": coupon.code,
            "coupon_type": coupon.coupon_type,
            "scope": coupon.scope,
            "business_id": coupon.business_id,
            "business_name": coupon.business.business_name if coupon.business else None,
            "is_reward": coupon.is_reward,
            "status": c_status,
            "uses_count": uses_count,
            "max_uses": max_uses,
            "remaining_uses": remaining_uses,
            "usage_rate_percent": usage_rate,
            "is_active": coupon.is_active,
            "valid_from": coupon.valid_from.isoformat() if coupon.valid_from else None,
            "valid_until": coupon.valid_until.isoformat() if coupon.valid_until else None,
        })

    return rows
