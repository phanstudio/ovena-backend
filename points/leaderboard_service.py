from __future__ import annotations

"""
points/leaderboard_service.py

Public API:
  - display_name_for_user(user)
  - get_live_leaderboard(limit=50, use_cache=True, user_type="customer")
  - get_my_live_rank(user, user_type="customer")
  - finalize_leaderboard_for_period(period=None)
  - get_snapshot_leaderboard(period, limit=50)
  - list_snapshot_periods()

"period" is always a date on the 1st of the month, e.g. date(2026, 7, 1).
Monthly leaderboards rank EARNED points (positive earning events plus any
reversals of earning events), excluding spending/redemption debits and
withdrawal-rejection hold releases.
"""

import calendar
import logging
from datetime import date, datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts.models import CustomerProfile, DriverProfile
from points.models import (
    MonthlyLeaderboardEntry,
    MonthlyLeaderboardSnapshot,
    PointsLedgerEntry,
)

logger = logging.getLogger(__name__)

User = get_user_model()

LIVE_LEADERBOARD_CACHE_TTL_SECONDS = 90
LIVE_LEADERBOARD_CACHE_KEY = "points:leaderboard:live:{user_type}:{period}"
LEADERBOARD_MAX_LIMIT = 100
VALID_USER_TYPES = ("customer", "driver", "all")

_EXCLUDED_EVENT_TYPES = (
    PointsLedgerEntry.EVENT_ORDER_PAYMENT,
    PointsLedgerEntry.EVENT_REDEMPTION,
)


def _month_bounds(period: date) -> tuple[date, date]:
    period_start = period.replace(day=1)
    last_day = calendar.monthrange(period_start.year, period_start.month)[1]
    period_end = period_start.replace(day=last_day)
    return period_start, period_end


def _month_datetime_bounds(period: date) -> tuple[datetime, datetime]:
    """Return [start_dt, next_month_start_dt) for index-friendly range scans."""
    period_start = period.replace(day=1)
    if period_start.month == 12:
        next_month = date(period_start.year + 1, 1, 1)
    else:
        next_month = date(period_start.year, period_start.month + 1, 1)

    start_dt = datetime(period_start.year, period_start.month, 1)
    end_dt = datetime(next_month.year, next_month.month, 1)
    if settings.USE_TZ:
        tz = timezone.get_current_timezone()
        start_dt = timezone.make_aware(start_dt, tz)
        end_dt = timezone.make_aware(end_dt, tz)
    return start_dt, end_dt


def _earned_entry_filter(prefix: str, start_dt: datetime, end_dt: datetime) -> Q:
    """
    Filter for ledger entries that contribute to monthly earned leaderboard
    score: inside [start_dt, end_dt), excluding order payments, withdrawal
    holds, and withdrawal-rejection hold releases.
    """
    return (
        Q(**{f"{prefix}created_at__gte": start_dt})
        & Q(**{f"{prefix}created_at__lt": end_dt})
        & ~Q(**{f"{prefix}event_type__in": _EXCLUDED_EVENT_TYPES})
        & ~Q(
            **{
                f"{prefix}event_type": PointsLedgerEntry.EVENT_ADJUSTMENT,
                f"{prefix}idempotency_key__startswith": "withdrawal_reject:",
            }
        )
    )


def display_name_for_user(user) -> str:
    """Resolve a human-readable display name for accounts.User (which has no name field)."""
    customer = getattr(user, "customer_profile", None)
    if customer and customer.name:
        return customer.name
    driver = getattr(user, "driver_profile", None)
    if driver:
        full_name = f"{driver.first_name or ''} {driver.last_name or ''}".strip()
        if full_name:
            return full_name
    return getattr(user, "identifier", "") or ""


def _user_type_for_user(user) -> str:
    if getattr(user, "customer_profile", None) is not None:
        return "customer"
    if getattr(user, "driver_profile", None) is not None:
        return "driver"
    return "other"


def current_period() -> date:
    return timezone.now().date().replace(day=1)


def previous_period(period: date | None = None) -> date:
    """The month before `period` (defaults to now) -- what finalize normally targets."""
    ref = (period or current_period()).replace(day=1)
    return (ref.replace(day=1) - timezone.timedelta(days=1)).replace(day=1)


def _clamp_limit(limit: int) -> int:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return min(limit, LEADERBOARD_MAX_LIMIT)


def _validate_user_type(user_type: str) -> str:
    normalized = (user_type or "customer").strip().lower()
    if normalized not in VALID_USER_TYPES:
        raise ValueError(f"Invalid user_type '{user_type}'. Must be one of: {', '.join(VALID_USER_TYPES)}.")
    return normalized


# ---------------------------------------------------------------------------
# Live (current month) -- always computed from the ledger, briefly cached
# ---------------------------------------------------------------------------

def get_live_leaderboard(limit: int = 50, use_cache: bool = True, user_type: str = "customer") -> list[dict]:
    """
    Current month's standings computed from earned ledger entries.
    Caches the top LEADERBOARD_MAX_LIMIT rows per (user_type, period) and
    slices to `limit` so varying `limit` values cannot fragment the cache.
    """
    user_type = _validate_user_type(user_type)
    clamped_limit = _clamp_limit(limit)

    period = current_period()
    cache_key = LIVE_LEADERBOARD_CACHE_KEY.format(period=period.isoformat(), user_type=user_type)

    if use_cache:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached[:clamped_limit]

    start_dt, end_dt = _month_datetime_bounds(period)

    if user_type == "customer":
        entry_q = _earned_entry_filter("user__points_entries__", start_dt, end_dt)
        rows = (
            CustomerProfile.objects.filter(entry_q)
            .annotate(
                points_this_month=Coalesce(
                    Sum("user__points_entries__points", filter=entry_q),
                    Value(0),
                )
            )
            .exclude(points_this_month__lte=0)
            .order_by("-points_this_month", "user_id")[:LEADERBOARD_MAX_LIMIT]
            .values("user_id", "name", "points_this_month")
        )
        results = [
            {
                "rank": idx + 1,
                "user_id": str(r["user_id"]),
                "name": r["name"] or "",
                "points": r["points_this_month"],
                "user_type": "customer",
            }
            for idx, r in enumerate(rows)
        ]
    elif user_type == "driver":
        entry_q = _earned_entry_filter("user__points_entries__", start_dt, end_dt)
        rows = (
            DriverProfile.objects.filter(entry_q)
            .annotate(
                points_this_month=Coalesce(
                    Sum("user__points_entries__points", filter=entry_q),
                    Value(0),
                )
            )
            .exclude(points_this_month__lte=0)
            .order_by("-points_this_month", "user_id")[:LEADERBOARD_MAX_LIMIT]
            .values("user_id", "first_name", "last_name", "points_this_month")
        )
        results = [
            {
                "rank": idx + 1,
                "user_id": str(r["user_id"]),
                "name": f"{r['first_name'] or ''} {r['last_name'] or ''}".strip(),
                "points": r["points_this_month"],
                "user_type": "driver",
            }
            for idx, r in enumerate(rows)
        ]
    else:  # "all"
        entry_q = _earned_entry_filter("points_entries__", start_dt, end_dt)
        users = (
            User.objects.filter(entry_q)
            .select_related("customer_profile", "driver_profile")
            .annotate(
                points_this_month=Coalesce(
                    Sum("points_entries__points", filter=entry_q),
                    Value(0),
                )
            )
            .exclude(points_this_month__lte=0)
            .order_by("-points_this_month", "id")[:LEADERBOARD_MAX_LIMIT]
        )
        results = [
            {
                "rank": idx + 1,
                "user_id": str(u.id),
                "name": display_name_for_user(u),
                "points": u.points_this_month,
                "user_type": _user_type_for_user(u),
            }
            for idx, u in enumerate(users)
        ]

    if use_cache:
        cache.set(cache_key, results, LIVE_LEADERBOARD_CACHE_TTL_SECONDS)
    return results[:clamped_limit]


def get_my_live_rank(user, user_type: str = "customer") -> dict:
    """
    Uncached single-user live rank for the current month using the same
    earned-points filter and user_type scope as get_live_leaderboard().
    """
    user_type = _validate_user_type(user_type)
    start_dt, end_dt = _month_datetime_bounds(current_period())

    my_q = _earned_entry_filter("", start_dt, end_dt)
    points = (
        PointsLedgerEntry.objects.filter(my_q, user=user).aggregate(total=Sum("points"))["total"]
        or 0
    )
    if points <= 0:
        return {"user_id": str(user.id), "points": points, "rank": None}

    if user_type == "customer":
        entry_q = _earned_entry_filter("user__points_entries__", start_dt, end_dt)
        ahead = (
            CustomerProfile.objects.filter(entry_q)
            .annotate(points_this_month=Coalesce(Sum("user__points_entries__points", filter=entry_q), Value(0)))
            .filter(Q(points_this_month__gt=points) | Q(points_this_month=points, user_id__lt=user.id))
            .count()
        )
    elif user_type == "driver":
        entry_q = _earned_entry_filter("user__points_entries__", start_dt, end_dt)
        ahead = (
            DriverProfile.objects.filter(entry_q)
            .annotate(points_this_month=Coalesce(Sum("user__points_entries__points", filter=entry_q), Value(0)))
            .filter(Q(points_this_month__gt=points) | Q(points_this_month=points, user_id__lt=user.id))
            .count()
        )
    else:
        entry_q = _earned_entry_filter("points_entries__", start_dt, end_dt)
        ahead = (
            User.objects.filter(entry_q)
            .annotate(points_this_month=Coalesce(Sum("points_entries__points", filter=entry_q), Value(0)))
            .filter(Q(points_this_month__gt=points) | Q(points_this_month=points, id__lt=user.id))
            .count()
        )

    return {"user_id": str(user.id), "points": points, "rank": ahead + 1}


# ---------------------------------------------------------------------------
# Finalize -- run once, right after a month ends (celery-beat / cron on 1st)
# ---------------------------------------------------------------------------

@transaction.atomic
def finalize_leaderboard_for_period(period: date | None = None) -> MonthlyLeaderboardSnapshot:
    """
    Freezes the standings for a completed month (`period`, defaults to last
    month). Idempotent: calling twice returns the existing snapshot.
    """
    target_period = (period or previous_period()).replace(day=1)
    if target_period >= current_period():
        raise ValueError("Cannot finalize an unfinished or future month")

    period_start, period_end = _month_bounds(target_period)

    existing = MonthlyLeaderboardSnapshot.objects.filter(period_start=period_start).first()
    if existing:
        logger.info("points.leaderboard.finalize.already_exists", extra={"period": str(period_start)})
        return existing

    start_dt, end_dt = _month_datetime_bounds(target_period)
    entry_q = _earned_entry_filter("points_entries__", start_dt, end_dt)

    rows = list(
        User.objects.filter(entry_q)
        .annotate(points_total=Coalesce(Sum("points_entries__points", filter=entry_q), Value(0)))
        .exclude(points_total__lte=0)
        .order_by("-points_total", "id")
        .values("id", "points_total")
    )

    try:
        with transaction.atomic():
            snapshot = MonthlyLeaderboardSnapshot.objects.create(
                period_start=period_start, period_end=period_end
            )
    except IntegrityError:
        existing = MonthlyLeaderboardSnapshot.objects.get(period_start=period_start)
        logger.info("points.leaderboard.finalize.race_existing", extra={"period": str(period_start)})
        return existing

    MonthlyLeaderboardEntry.objects.bulk_create(
        [
            MonthlyLeaderboardEntry(
                snapshot=snapshot, user_id=row["id"], points=row["points_total"], rank=idx + 1
            )
            for idx, row in enumerate(rows)
        ]
    )

    logger.info(
        "points.leaderboard.finalized",
        extra={"period": str(period_start), "entry_count": len(rows)},
    )
    return snapshot


# ---------------------------------------------------------------------------
# Read a past, finalized month
# ---------------------------------------------------------------------------

def get_snapshot_leaderboard(period: date, limit: int = 50) -> list[dict]:
    clamped_limit = _clamp_limit(limit)
    period_start = period.replace(day=1)
    entries = (
        MonthlyLeaderboardEntry.objects.filter(snapshot__period_start=period_start)
        .select_related("user__customer_profile", "user__driver_profile")
        .order_by("rank")[:clamped_limit]
    )
    return [
        {
            "rank": e.rank,
            "user_id": str(e.user_id),
            "name": display_name_for_user(e.user),
            "points": e.points,
        }
        for e in entries
    ]


def list_snapshot_periods() -> list[date]:
    return list(
        MonthlyLeaderboardSnapshot.objects.order_by("-period_start").values_list("period_start", flat=True)
    )
