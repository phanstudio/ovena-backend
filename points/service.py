from __future__ import annotations

"""
points/service.py

Public API:
  - get_points_balance(user)
  - award_referral_success(referrer, referred_user, idempotency_key)
  - award_referred_first_order(referrer, sale, idempotency_key)
  - award_order_streak(user, sale, streak_count, idempotency_key)
  - award_order_milestone_scratch_card(user, sale, order_number, scratched_points, idempotency_key)
  - award_order_rated(user, rating, idempotency_key)
  - award_refund_compensation(user, sale, idempotency_key, points=None)
  - reverse_points_award(entry, reason)
  - reverse_referral_points_for_sale(sale, reason)
  - create_points_withdrawal_request(user, points_requested, idempotency_key)
  - resolve_points_withdrawal_request(withdrawal_id, new_status)
  - pay_order_with_points(customer, order)
  - refund_order_points(order, reason)

Every write goes through _award_points(). Nothing else in the codebase
should create a PointsLedgerEntry directly.
"""

from decimal import Decimal, ROUND_HALF_UP
import logging

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from points.models import PointsEventRule, PointsLedgerEntry, PointsWithdrawalRequest

logger = logging.getLogger(__name__)

MINIMUM_WITHDRAWAL_POINTS = 1000

# Fallback values used only if no PointsEventRule row exists yet for a given
# event type. If a DB row exists with is_active=False, the rule is disabled
# and does NOT fall back to these defaults.
_DEFAULT_FLAT_POINTS = {
    PointsLedgerEntry.EVENT_REFERRAL_SUCCESS: 200,
    PointsLedgerEntry.EVENT_REFERRED_FIRST_ORDER: 1000,
    PointsLedgerEntry.EVENT_ORDER_STREAK_5: 250,
    PointsLedgerEntry.EVENT_ORDER_RATED: 20,
    PointsLedgerEntry.EVENT_REFUND_COMPENSATION: 150,
}
_DEFAULT_RANGE_POINTS = {
    PointsLedgerEntry.EVENT_ORDER_MILESTONE_5: (50, 500),
}

_WITHDRAWAL_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"approved", "rejected", "paid"},
    "approved": {"paid", "rejected"},
    "rejected": set(),
    "paid": set(),
}


def get_points_balance(user) -> int:
    result = PointsLedgerEntry.objects.filter(user=user).aggregate(total=Sum("points"))
    return result["total"] or 0


def _flat_points_for(event_type: str) -> int | None:
    """
    Look up a flat point value: DB rule first, hardcoded default only if no
    DB rule exists for this event_type. Returns None when a DB rule exists
    with is_active=False (explicitly disabled by admin).
    """
    rule = PointsEventRule.objects.filter(event_type=event_type).first()
    if rule is not None:
        if not rule.is_active:
            return None
        if rule.points_value is not None:
            return rule.points_value
        raise ValueError(f"Active rule for '{event_type}' is missing points_value")
    if event_type in _DEFAULT_FLAT_POINTS:
        return _DEFAULT_FLAT_POINTS[event_type]
    raise ValueError(f"No active flat points rule configured for '{event_type}'")


def _range_for(event_type: str) -> tuple[int, int] | None:
    """
    Look up a (min, max) range: DB rule first, hardcoded default only if no
    DB rule exists. Returns None when a DB rule exists with is_active=False.
    """
    rule = PointsEventRule.objects.filter(event_type=event_type).first()
    if rule is not None:
        if not rule.is_active:
            return None
        if rule.min_points is not None and rule.max_points is not None:
            return rule.min_points, rule.max_points
        raise ValueError(f"Active ranged rule for '{event_type}' is missing min_points/max_points")
    if event_type in _DEFAULT_RANGE_POINTS:
        return _DEFAULT_RANGE_POINTS[event_type]
    raise ValueError(f"No active ranged points rule configured for '{event_type}'")


def get_milestone_scratch_card_range() -> tuple[int, int] | None:
    """Public helper for callers needing the active scratch-card range."""
    return _range_for(PointsLedgerEntry.EVENT_ORDER_MILESTONE_5)


@transaction.atomic
def _award_points(*, user, event_type: str, points: int, proof, idempotency_key: str, notes: str = ""):
    """
    Core primitive -- the only place that writes PointsLedgerEntry rows.

    - Locks the user row with select_for_update() to serialize all balance
      mutations and guarantee accurate balance_after snapshots.
    - idempotency_key must be deterministic per event so retries/replays
      never double-award.
    """
    if points == 0:
        raise ValueError("Points ledger entry amount cannot be zero")

    # Serialize all ledger writes for this user
    user.__class__.objects.select_for_update().filter(pk=user.pk).exists()

    existing = PointsLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        logger.info("points.ledger.replay", extra={"idempotency_key": idempotency_key})
        return existing

    try:
        with transaction.atomic():
            entry = PointsLedgerEntry.objects.create(
                user=user,
                event_type=event_type,
                points=points,
                balance_after=get_points_balance(user) + points,
                proof_content_type=ContentType.objects.get_for_model(proof) if proof is not None else None,
                proof_object_id=str(proof.pk) if proof is not None else None,
                idempotency_key=idempotency_key,
                notes=notes,
            )
    except IntegrityError:
        existing = PointsLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            logger.info("points.ledger.replay_race", extra={"idempotency_key": idempotency_key})
            return existing
        raise

    logger.info(
        "points.ledger.created",
        extra={
            "user_id": str(user.id),
            "event_type": event_type,
            "points": points,
            "entry_id": str(entry.id),
        },
    )
    return entry


# ---------------------------------------------------------------------------
# Event API -- one function per earning rule.
# ---------------------------------------------------------------------------

def award_referral_success(*, referrer, referred_user, idempotency_key: str):
    points = _flat_points_for(PointsLedgerEntry.EVENT_REFERRAL_SUCCESS)
    if not points:
        return None
    return _award_points(
        user=referrer,
        event_type=PointsLedgerEntry.EVENT_REFERRAL_SUCCESS,
        points=points,
        proof=referred_user,
        idempotency_key=idempotency_key,
    )


def award_referred_first_order(*, referrer, sale, idempotency_key: str):
    points = _flat_points_for(PointsLedgerEntry.EVENT_REFERRED_FIRST_ORDER)
    if not points:
        return None
    return _award_points(
        user=referrer,
        event_type=PointsLedgerEntry.EVENT_REFERRED_FIRST_ORDER,
        points=points,
        proof=sale,
        idempotency_key=idempotency_key,
    )


def award_order_streak(*, user, sale, streak_count: int, idempotency_key: str):
    """streak_count is the caller's running count; only fires on positive multiples of 5."""
    if streak_count <= 0 or streak_count % 5 != 0:
        return None
    points = _flat_points_for(PointsLedgerEntry.EVENT_ORDER_STREAK_5)
    if not points:
        return None
    return _award_points(
        user=user,
        event_type=PointsLedgerEntry.EVENT_ORDER_STREAK_5,
        points=points,
        proof=sale,
        idempotency_key=idempotency_key,
        notes=f"Streak count {streak_count}",
    )


def award_order_milestone_scratch_card(
    *, user, sale, order_number: int, scratched_points: int, idempotency_key: str
):
    """
    scratched_points is whatever the scratch-card reveal produced. Validated
    against the configured range so a bug upstream can't award outside it.
    """
    if order_number <= 0 or order_number % 5 != 0:
        raise ValueError("Scratch card milestone only fires on every positive 5th order")
    bounds = _range_for(PointsLedgerEntry.EVENT_ORDER_MILESTONE_5)
    if bounds is None:
        return None
    lo, hi = bounds
    if not (lo <= scratched_points <= hi):
        raise ValueError(f"Scratch card points must be between {lo} and {hi}")
    return _award_points(
        user=user,
        event_type=PointsLedgerEntry.EVENT_ORDER_MILESTONE_5,
        points=scratched_points,
        proof=sale,
        idempotency_key=idempotency_key,
        notes=f"Scratch card reveal on order #{order_number}",
    )


def award_order_rated(*, user, rating, idempotency_key: str):
    points = _flat_points_for(PointsLedgerEntry.EVENT_ORDER_RATED)
    if not points:
        return None
    return _award_points(
        user=user,
        event_type=PointsLedgerEntry.EVENT_ORDER_RATED,
        points=points,
        proof=rating,
        idempotency_key=idempotency_key,
    )


def award_refund_compensation(*, user, sale, idempotency_key: str, points: int | None = None):
    if points is None:
        points = _flat_points_for(PointsLedgerEntry.EVENT_REFUND_COMPENSATION)
        if not points:
            return None
    if points <= 0:
        raise ValueError("Refund compensation points must be positive")
    return _award_points(
        user=user,
        event_type=PointsLedgerEntry.EVENT_REFUND_COMPENSATION,
        points=points,
        proof=sale,
        idempotency_key=idempotency_key,
        notes="Compensation points for refunded order",
    )


# ---------------------------------------------------------------------------
# Reversal -- never delete, insert a negative row that references the original
# ---------------------------------------------------------------------------

@transaction.atomic
def reverse_points_award(entry: PointsLedgerEntry, reason: str):
    if entry.points <= 0:
        raise ValueError("Only positive (credit) entries can be reversed")
    return _award_points(
        user=entry.user,
        event_type=PointsLedgerEntry.EVENT_ADJUSTMENT,
        points=-entry.points,
        proof=entry,
        idempotency_key=f"reversal:{entry.id}",
        notes=f"Reversal of {entry.id}: {reason}",
    )


@transaction.atomic
def reverse_referral_points_for_sale(sale, reason: str = "Order refunded"):
    """
    If a refunded Sale previously awarded referred_first_order points to a
    referrer, reverse those points and reset the referral's converted_at so
    the refunded order does not count as a successful referral.
    """
    from referrals.models import ProfileReferral

    sale_ct = ContentType.objects.get_for_model(sale)
    entries = list(
        PointsLedgerEntry.objects.select_related("user").filter(
            event_type=PointsLedgerEntry.EVENT_REFERRED_FIRST_ORDER,
            proof_content_type=sale_ct,
            proof_object_id=str(sale.pk),
            points__gt=0,
        )
    )
    reversals = [
        reverse_points_award(entry, reason=f"Referred order refunded: {reason}")
        for entry in entries
    ]
    if entries or getattr(sale, "payer_id", None):
        ProfileReferral.objects.filter(
            referee_user_id=sale.payer_id,
            converted_at__isnull=False,
        ).update(converted_at=None)
    return reversals


# ---------------------------------------------------------------------------
# Redemption / Withdrawals
# ---------------------------------------------------------------------------

@transaction.atomic
def create_points_withdrawal_request(*, user, points_requested: int, idempotency_key: str):
    if points_requested < MINIMUM_WITHDRAWAL_POINTS:
        raise ValueError(f"Minimum withdrawal is {MINIMUM_WITHDRAWAL_POINTS} points")

    raw_key = (idempotency_key or "").strip()
    if not raw_key:
        raise ValueError("idempotency_key is required")

    # Namespace user-supplied keys per user so they can never collide with
    # system event keys or another user's withdrawal keys.
    scoped_key = f"withdrawal:{user.id}:{raw_key}"
    if len(scoped_key) > 150:
        raise ValueError("idempotency_key is too long")

    # Lock user row to prevent concurrent overdraw / double-spend.
    user.__class__.objects.select_for_update().filter(pk=user.pk).exists()

    existing = PointsWithdrawalRequest.objects.filter(
        user=user, ledger_entry__idempotency_key=scoped_key
    ).first()
    if existing:
        return existing

    balance = get_points_balance(user)
    if points_requested > balance:
        raise ValueError("Insufficient points balance")

    hold_entry = _award_points(
        user=user,
        event_type=PointsLedgerEntry.EVENT_REDEMPTION,
        points=-points_requested,
        proof=None,
        idempotency_key=scoped_key,
        notes="Hold for points withdrawal request",
    )
    if hold_entry.user_id != user.id or hold_entry.event_type != PointsLedgerEntry.EVENT_REDEMPTION:
        raise ValueError("Idempotency key conflict with a non-withdrawal ledger entry")

    return PointsWithdrawalRequest.objects.create(
        user=user,
        points_requested=points_requested,
        ledger_entry=hold_entry,
    )


@transaction.atomic
def resolve_points_withdrawal_request(*, withdrawal_id: str, new_status: str) -> PointsWithdrawalRequest:
    """
    Atomically transition a PointsWithdrawalRequest to approved/rejected/paid.
    Rejecting releases the held points via a compensating credit entry.
    """
    instance = (
        PointsWithdrawalRequest.objects.select_for_update(of=("self",))
        .select_related("user", "ledger_entry")
        .get(pk=withdrawal_id)
    )

    if instance.status == "paid":
        raise ValueError(
            "This request has already been paid and can't be modified here. "
            "Corrections after payout go through the payments ledger, not the points ledger."
        )

    allowed = _WITHDRAWAL_TRANSITIONS.get(instance.status, set())
    if new_status not in allowed:
        raise ValueError(
            f"Cannot transition withdrawal request from '{instance.status}' to '{new_status}'."
        )

    instance.status = new_status
    instance.resolved_at = timezone.now()
    instance.save(update_fields=["status", "resolved_at"])

    if new_status == "rejected" and instance.ledger_entry_id:
        _award_points(
            user=instance.user,
            event_type=PointsLedgerEntry.EVENT_ADJUSTMENT,
            points=instance.points_requested,
            proof=instance.ledger_entry,
            idempotency_key=f"withdrawal_reject:{instance.id}",
            notes=f"Withdrawal request {instance.id} rejected — held points released",
        )

    return instance


# ---------------------------------------------------------------------------
# Order Payment & Refund with Points
# ---------------------------------------------------------------------------

class InsufficientPoints(Exception):
    pass


def _points_amount_for_order(order) -> int:
    total = Decimal(str(order.grand_total))
    return int(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def initialize_order_points_sale(order, amount_ngn: int | None = None):
    from payments.services.sale_service import initialize_points_sale

    branch = order.branch
    if not branch:
        raise ValueError("Order has no branch")

    business_owner_id = None
    business = getattr(branch, "business", None)
    admin = getattr(business, "admin", None) if business else None
    if admin and admin.user_id:
        business_owner_id = str(admin.user_id)

    if not business_owner_id:
        raise ValueError("Branch has no business owner user")

    total_ngn = amount_ngn if amount_ngn is not None else _points_amount_for_order(order)
    amount_kobo = int(total_ngn * 100)

    items_total_kobo = int(Decimal(str(order.subtotal)) * 100)
    delivery_fee_kobo = int(Decimal(str(order.delivery_price)) * 100)
    platform_fee_percent = float(order.ovena_commission or 5)

    return initialize_points_sale(
        payer_id=str(order.orderer.user_id),
        driver_id=str(order.driver.user_id) if order.driver_id else None,
        business_owner_id=business_owner_id,
        amount_kobo=amount_kobo,
        metadata={
            "order_id": str(order.id),
            "order_number": order.order_number,
            "split_rule": "order_v1",
            "items_total_kobo": items_total_kobo,
            "delivery_fee_kobo": delivery_fee_kobo,
            "platform_fee_type": "percent",
            "platform_fee_percent": platform_fee_percent,
            "platform_fee_fixed_kobo": 500 * 100,
        },
    )


@transaction.atomic
def pay_order_with_points(customer, order):
    """
    Safely debits customer points balance with select_for_update locking on
    both Order and User, and initializes a points sale for the exact debited
    amount.
    """
    from menu.models import Order, OrderStatus

    user = customer.user

    # Lock order and user rows to serialize payment & points writes
    locked_order = Order.objects.select_for_update(of=("self",)).select_related(
        "branch__business__admin", "orderer__user", "driver__user"
    ).get(pk=order.pk)
    user.__class__.objects.select_for_update().filter(pk=user.pk).exists()

    idempotency_key = f"order_payment:{locked_order.id}"
    existing = PointsLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        logger.info("pay_order_with_points: idempotent replay for order %s", locked_order.id)
        return existing

    if locked_order.sale_id is not None:
        raise ValueError("A payment has already been initiated for this order")
    if locked_order.status not in (
        OrderStatus.PAYMENT_PENDING,
        OrderStatus.AWAITING_PAYMENT_METHOD,
    ):
        raise ValueError(f"Order cannot be paid with points in status '{locked_order.status}'")

    amount = _points_amount_for_order(locked_order)
    if amount <= 0:
        raise ValueError("Order total must be greater than zero to pay with points")

    balance = get_points_balance(user)
    if balance < amount:
        raise InsufficientPoints(f"Points balance {balance} is less than order total {amount}")

    entry = _award_points(
        user=user,
        event_type=PointsLedgerEntry.EVENT_ORDER_PAYMENT,
        points=-amount,
        proof=locked_order,
        idempotency_key=idempotency_key,
        notes=f"Order {locked_order.order_number} paid with points",
    )

    sale_result = initialize_order_points_sale(locked_order, amount_ngn=amount)
    locked_order.sale_id = sale_result["sale_id"]
    locked_order.status = OrderStatus.PENDING
    locked_order.save(update_fields=["sale_id", "status"])

    # Sync caller's in-memory order instance
    order.sale_id = locked_order.sale_id
    order.status = locked_order.status

    return entry


@transaction.atomic
def refund_order_points(order, reason: str = "Order cancelled"):
    """
    Restores the exact points debited for an order that was paid with points
    and subsequently cancelled/refunded. Returns None if the order was not
    paid with points.
    """
    if not order or not getattr(order, "orderer", None) or not getattr(order.orderer, "user", None):
        return None

    payment_entry = PointsLedgerEntry.objects.filter(
        idempotency_key=f"order_payment:{order.id}",
        event_type=PointsLedgerEntry.EVENT_ORDER_PAYMENT,
    ).first()
    if not payment_entry:
        return None

    user = order.orderer.user
    amount = abs(payment_entry.points)
    idempotency_key = f"order_refund:{order.id}"
    return _award_points(
        user=user,
        event_type=PointsLedgerEntry.EVENT_REFUND_COMPENSATION,
        points=amount,
        proof=order,
        idempotency_key=idempotency_key,
        notes=f"Refund of {amount} points for order #{order.order_number}: {reason}",
    )
